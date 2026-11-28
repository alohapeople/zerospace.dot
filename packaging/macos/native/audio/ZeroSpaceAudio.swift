import Foundation
import AVFoundation
import Speech
import Darwin

// Finite helper. Only prepare-assets may request a download; no microphone or subprocesses.
enum AudioFailure: Error { case invalidInput, unavailable, invalidOutput }

enum PCM {
    static func decode(_ source: URL, _ destination: URL) throws {
        guard source.path != destination.path,
              !FileManager.default.fileExists(atPath: destination.path) else {
            throw AudioFailure.invalidInput
        }
        let input = try AVAudioFile(forReading: source, commonFormat: .pcmFormatFloat32,
                                    interleaved: false)
        guard input.length > 0,
              let format = AVAudioFormat(commonFormat: .pcmFormatFloat32,
                                         sampleRate: 16000, channels: 1, interleaved: false),
              let converter = AVAudioConverter(from: input.processingFormat, to: format),
              let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4096) else {
            throw AudioFailure.invalidInput
        }
        let settings: [String: Any] = [AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: 16000, AVNumberOfChannelsKey: 1, AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false]
        let output = try AVAudioFile(forWriting: destination, settings: settings,
                                     commonFormat: .pcmFormatFloat32, interleaved: false)
        var frames: Int64 = 0
        var readError: Error?
        while true {
            var error: NSError?
            let status = converter.convert(to: buffer, error: &error) { requested, flag in
                guard readError == nil, input.framePosition < input.length else {
                    flag.pointee = .endOfStream; return nil
                }
                guard let chunk = AVAudioPCMBuffer(pcmFormat: input.processingFormat,
                                                   frameCapacity: min(requested, 16384)) else {
                    readError = AudioFailure.invalidInput
                    flag.pointee = .endOfStream; return nil
                }
                do { try input.read(into: chunk, frameCount: chunk.frameCapacity) }
                catch { readError = error; flag.pointee = .endOfStream; return nil }
                flag.pointee = chunk.frameLength == 0 ? .endOfStream : .haveData
                return chunk.frameLength == 0 ? nil : chunk
            }
            if let readError { throw readError }
            if let error { throw error }
            if status == .error { throw AudioFailure.invalidOutput }
            if buffer.frameLength > 0 {
                try output.write(from: buffer)
                frames += Int64(buffer.frameLength)
            }
            if status == .endOfStream { break }
            if buffer.frameLength == 0 { throw AudioFailure.invalidOutput }
        }
        let expected = Double(input.length) / input.processingFormat.sampleRate
        guard frames > 0, abs(Double(frames) / 16000 - expected) < 0.1 else {
            throw AudioFailure.invalidOutput
        }
    }
}

@available(macOS 26.0, *)
enum Recognition {
    static func module(_ locale: Locale) -> SpeechTranscriber {
        SpeechTranscriber(locale: locale, transcriptionOptions: [],
                          reportingOptions: [], attributeOptions: [])
    }
    static func capabilities(_ requested: String) async -> [String: Any] {
        let available = SpeechTranscriber.isAvailable
        let supported = await SpeechTranscriber.supportedLocales
        let selected: Locale?
        if requested == "und" { selected = nil }
        else { selected = await SpeechTranscriber.supportedLocale(equivalentTo: Locale(identifier: requested)) }
        var suggested: String? = nil
        if available, let preferred = Locale.preferredLanguages.first {
            let systemLocale = Locale(identifier: preferred)
            if let equivalent = await SpeechTranscriber.supportedLocale(equivalentTo: systemLocale),
               equivalent.language.languageCode == systemLocale.language.languageCode,
               supported.contains(equivalent) { suggested = equivalent.identifier }
        }
        var ready = false
        if available, let selected {
            let installed = await SpeechTranscriber.installedLocales
            let status = await AssetInventory.status(forModules: [module(selected)])
            ready = installed.contains(selected) && status == .installed
        }
        return ["status": "OK", "available": available, "ready": ready,
                "locale": selected?.identifier as Any? ?? NSNull(),
                "suggested_locale": suggested as Any? ?? NSNull(),
                "supported_locales": supported.map(\.identifier).sorted()]
    }
    static func prepare(_ requested: String) async throws -> [String: Any] {
        let before = await capabilities(requested)
        guard before["available"] as? Bool == true,
              (before["supported_locales"] as? [String])?.contains(requested) == true else {
            throw AudioFailure.unavailable
        }
        let modules = [module(Locale(identifier: requested))]
        // The API reserves this locale. Never release another consumer's reservation.
        if let request = try await AssetInventory.assetInstallationRequest(supporting: modules) {
            let observer = Task {
                while !Task.isCancelled {
                    Main.emit(["event": "download", "fraction": max(0, min(1, request.progress.fractionCompleted))])
                    do { try await Task.sleep(nanoseconds: 1_000_000_000) } catch { return }
                }
            }
            do {
                try await request.downloadAndInstall()
                observer.cancel()
                await observer.value
            } catch {
                observer.cancel()
                await observer.value
                throw error
            }
        }
        let after = await capabilities(requested)
        guard after["ready"] as? Bool == true else { throw AudioFailure.unavailable }
        return after
    }
    static func transcribe(_ source: URL, locale: String) async throws -> [String: Any] {
        let cap = await capabilities(locale)
        guard cap["ready"] as? Bool == true, let selected = cap["locale"] as? String else {
            throw AudioFailure.unavailable
        }
        let transcriber = module(Locale(identifier: selected))
        let file = try AVAudioFile(forReading: source)
        guard file.length > 0, file.fileFormat.sampleRate == 16000,
              file.fileFormat.channelCount == 1 else { throw AudioFailure.invalidInput }
        let analyzer = SpeechAnalyzer(modules: [transcriber])
        let collector = Task { () throws -> String in
            var parts: [String] = []
            for try await result in transcriber.results where result.isFinal {
                parts.append(String(result.text.characters))
            }
            return parts.joined(separator: " ").trimmingCharacters(in: .whitespacesAndNewlines)
        }
        do {
            _ = try await analyzer.analyzeSequence(from: file)
            try await analyzer.finalizeAndFinishThroughEndOfInput()
            let text = try await collector.value
            guard !text.isEmpty else { throw AudioFailure.invalidOutput }
            return ["status": "OK", "transcript": text, "language": selected]
        } catch {
            collector.cancel()
            await analyzer.cancelAndFinishNow()
            throw error
        }
    }
}

@main
struct Main {
    static func emit(_ value: [String: Any]) {
        if let data = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]) {
            FileHandle.standardOutput.write(data)
            FileHandle.standardOutput.write(Data([10]))
        }
    }
    static func main() async {
        let args = Array(CommandLine.arguments.dropFirst())
        do {
            if args.count == 3, args[0] == "decode" {
                try PCM.decode(URL(fileURLWithPath: args[1]), URL(fileURLWithPath: args[2]))
                emit(["status": "OK"])
            } else if args.count == 2, args[0] == "capabilities" {
                if #available(macOS 26.0, *) { emit(await Recognition.capabilities(args[1])) }
                else { emit(["status": "OK", "available": false, "ready": false,
                             "locale": NSNull(), "suggested_locale": NSNull(), "supported_locales": []]) }
            } else if args.count == 2, args[0] == "prepare-assets" {
                if #available(macOS 26.0, *) { emit(try await Recognition.prepare(args[1])) }
                else { throw AudioFailure.unavailable }
            } else if args.count == 3, args[0] == "transcribe" {
                if #available(macOS 26.0, *) {
                    emit(try await Recognition.transcribe(URL(fileURLWithPath: args[1]), locale: args[2]))
                } else { throw AudioFailure.unavailable }
            } else { throw AudioFailure.invalidInput }
        } catch {
            // Never emit paths, recognized text or framework exception descriptions on failure.
            emit(["status": "ERROR", "code": error is AudioFailure ? String(describing: error) : "audioFailed"])
            exit(1)
        }
    }
}

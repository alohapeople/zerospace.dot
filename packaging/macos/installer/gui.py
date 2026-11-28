"""Short-lived AppKit presentation for the authenticated external installer."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time


LOCALES = ("de_AT de_CH de_DE en_AU en_CA en_GB en_IE en_IN en_NZ en_SG en_US en_ZA "
           "es_CL es_ES es_MX es_US fr_BE fr_CA fr_CH fr_FR it_CH it_IT ja_JP ko_KR "
           "pt_BR pt_PT yue_CN zh_CN zh_HK zh_TW").split()


SCRIPT = r'''
ObjC.import('Cocoa');
function run(argv) {
    var statePath = argv[0], logPath = argv[1], actionPath = argv[2], mode = argv[3], initialLocale = argv[4], autoClick = argv[5] === '1';
    var app = $.NSApplication.sharedApplication;
    app.setActivationPolicy($.NSApplicationActivationPolicyRegular);
    app.setApplicationIconImage($.NSWorkspace.sharedWorkspace.iconForFileType($('app')));
    if (argv[6]) {
        var icon = $.NSImage.alloc.initWithContentsOfFile($(argv[6]));
        if (icon && icon.isValid) app.setApplicationIconImage(icon);
    }
    var window = $.NSWindow.alloc.initWithContentRectStyleMaskBackingDefer(
        $.NSMakeRect(0, 0, 576, 540), $.NSWindowStyleMaskTitled | $.NSWindowStyleMaskClosable,
        $.NSBackingStoreBuffered, false);
    window.setTitle($('ZeroSpace Installer'));
    window.setReleasedWhenClosed(false);
    var content = window.contentView;
    var title = $.NSTextField.labelWithString($('ZeroSpace'));
    title.setFrame($.NSMakeRect(32, 453, 512, 38));
    title.setFont($.NSFont.systemFontOfSizeWeight(24, $.NSFontWeightSemibold));
    title.setStringValue($(mode === 'update' ? 'Update ZeroSpace' : 'Install ZeroSpace'));
    content.addSubview(title);
    var language = $.NSPopUpButton.alloc.initWithFramePullsDown($.NSMakeRect(32, 391, 512, 32), false);
    var options = 'de_AT de_CH de_DE en_AU en_CA en_GB en_IE en_IN en_NZ en_SG en_US en_ZA es_CL es_ES es_MX es_US fr_BE fr_CA fr_CH fr_FR it_CH it_IT ja_JP ko_KR pt_BR pt_PT yue_CN zh_CN zh_HK zh_TW'.split(' ');
    options.forEach(function(value) {language.addItemWithTitle($(value));});
    language.selectItemWithTitle($(options.indexOf(initialLocale) >= 0 ? initialLocale : 'en_US'));
    language.setHidden(argv[7] === '0');
    content.addSubview(language);
    var status = $.NSTextField.wrappingLabelWithString($(mode === 'update' ? 'Ready to update.' : 'Ready to install.'));
    status.setFrame($.NSMakeRect(32, 316, 512, 38));
    status.setFont($.NSFont.systemFontOfSize(14));
    content.addSubview(status);
    var progress = $.NSProgressIndicator.alloc.initWithFrame($.NSMakeRect(32, 292, 512, 16));
    progress.setStyle($.NSProgressIndicatorStyleBar);
    progress.setAccessibilityLabel($(mode === 'update' ? 'Update progress' : 'Installation progress'));
    progress.setIndeterminate(true);progress.setHidden(true);
    content.addSubview(progress);
    var started = false;
    ObjC.registerSubclass({name: 'ZSExternalInstallerActions', superclass: 'NSObject', methods: {
        'start:': {types: ['void', ['id']], implementation: function(sender) {
            if (started) return;
            var locale = ObjC.unwrap(language.titleOfSelectedItem);
            var payload = $(JSON.stringify({action: 'start', locale: locale}));
            if (!payload.writeToFileAtomicallyEncodingError($(actionPath), true, $.NSUTF8StringEncoding, null)) return;
            started = true;
            sender.setEnabled(false);language.setEnabled(false);
            status.setStringValue($('Checking this Mac…'));
            progress.setHidden(false);progress.setIndeterminate(true);progress.startAnimation(null);
        }},
        'viewLog:': {types: ['void', ['id']], implementation: function(sender) {
            $.NSWorkspace.sharedWorkspace.openURL($.NSURL.fileURLWithPath($(logPath)));
        }}
    }});
    var handler = $.ZSExternalInstallerActions.alloc.init;
    var log = $.NSButton.buttonWithTitleTargetAction($('View Log'), handler, 'viewLog:');
    log.setFrame($.NSMakeRect(32, 32, 110, 34));
    content.addSubview(log);
    var action = $.NSButton.buttonWithTitleTargetAction($(mode === 'update' ? 'Update' : 'Install'), handler, 'start:');
    action.setFrame($.NSMakeRect(434, 32, 110, 34));
    content.addSubview(action);
    window.center;
    window.makeKeyAndOrderFront(null);
    app.activateIgnoringOtherApps(true);
    if (autoClick) action.performClick(null);
    var last = '', completedAt = 0, startedAt = $.NSDate.date.timeIntervalSince1970;
    var timer = $.NSTimer.scheduledTimerWithTimeIntervalRepeatsBlock(0.2, true, function() {
        var now = $.NSDate.date.timeIntervalSince1970;
        if (!window.isVisible || now - startedAt >= 1800 || (completedAt && now - completedAt > 4)) {
            app.terminate(null);
            return;
        }
        log.setEnabled($.NSFileManager.defaultManager.fileExistsAtPath($(logPath)));
        var source = $.NSString.stringWithContentsOfFileEncodingError($(statePath), $.NSUTF8StringEncoding, null);
        if (source) {
            var value = ObjC.unwrap(source);
            if (value !== last) {
                last = value;
                try {
                    var event = JSON.parse(value), phase = event.phase;
                    var updating = event.command === 'update';
                    var text = 'Checking this Mac…';
                    if (phase === 'acquire') text = updating ? 'Downloading update…' : 'Downloading installation files…';
                    else if (phase === 'download-attempt') text = event.attempt > 1 ?
                        'Retrying download (' + (event.attempt - 1) + ' of 3)…' : 'Downloading installation files…';
                    else if (phase === 'download-bytes') {
                        text = updating ? 'Downloading update…' : 'Downloading installation files…';
                        if (event.total > 0) {
                            text += ' ' + Math.floor(100 * event.received / event.total) + '%';
                            progress.setIndeterminate(false);
                            progress.setDoubleValue(100 * event.received / event.total);
                        } else progress.setIndeterminate(true);
                    }
                    else if (phase === 'verified') text = 'Verifying files…';
                    else if (phase === 'prepare' || phase === 'PREPARED') text = 'Preparing ZeroSpace…';
                    else if (phase.indexOf('WAITING_') === 0) text = 'Waiting for the current turn to finish…';
                    else if (phase === 'codex-project-action' || phase === 'update-error' || (phase === 'failed' && event.reason)) text = event.reason;
                    else if (phase.indexOf('STOPPED_') === 0 || phase.indexOf('NEW_') === 0)
                        text = updating ? 'Updating ZeroSpace…' : 'Installing ZeroSpace…';
                    else if (phase.indexOf('STARTED_') === 0) text = 'Starting services…';
                    else if (phase === 'VERIFIED') text = 'Checking services…';
                    else if (phase === 'complete') text = 'Installation complete.' +
                        ($.NSRunningApplication.runningApplicationsWithBundleIdentifier('com.openai.codex').count ?
                        ' Restart Codex when convenient to load the new ZeroSpace connector.' : '');
                    else if (phase === 'retryable' || phase === 'failed') text = event.error_code === 'CODEX_REQUIRED' ?
                        'Codex is required. Install Codex, then try again.' :
                        event.error_code === 'download_failed' ? 'Download failed. Check your connection and try again.' :
                        'Installation could not be completed. View Log for details.';
                    status.setStringValue($(text));
                    if (phase === 'retryable') {
                        started = false;action.setTitle($('Retry'));action.setEnabled(true);language.setEnabled(true);
                        progress.setHidden(true);progress.stopAnimation(null);
                        if (autoClick) action.performClick(null);
                    }
                    if (phase === 'complete' || phase === 'failed') completedAt = $.NSDate.date.timeIntervalSince1970;
                    else if (phase !== 'download-bytes') {progress.setIndeterminate(true);progress.startAnimation(null);}
                } catch (error) {}
            }
        }
    });
    app.run;
    timer.invalidate;
}
'''


def _dock_icon(root: Path, directory: Path) -> str:
    path = root / "config/dock-icon.png"
    try:
        if any(parent.is_symlink() for parent in path.parents):
            return ""
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024 * 1024:
                return ""
            data = stream.read(16 * 1024 * 1024 + 1)
        if (len(data) < 24 or len(data) > 16 * 1024 * 1024 or data[:8] != b"\x89PNG\r\n\x1a\n"
                or data[12:16] != b"IHDR" or any(not 0 < int.from_bytes(data[i:i + 4], "big") <= 4096 for i in (16, 20))):
            return ""
        copied = directory / "dock-icon.png"
        copied.write_bytes(data)
        return str(copied)
    except OSError:
        return ""


class Presentation:
    def __init__(self, root: Path, command: str, initial_locale: str | None = None, *, auto_click: bool = False, choose_locale: bool | None = None) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix=".ZeroSpace.gui.", dir=root.parent)
        directory = Path(self.directory.name)
        self.state = directory / "state.json"
        self.action = directory / "action.json"
        script = directory / "installer-ui.js"
        script.write_text(SCRIPT, encoding="utf-8")
        os.chmod(script, 0o600)
        self.log = root / "logs/installer.log"
        self.command = command
        if choose_locale is None:
            choose_locale = command == "install"
        self.process = subprocess.Popen(["/usr/bin/osascript", "-l", "JavaScript", str(script), str(self.state), str(self.log),
                                         str(self.action), command, initial_locale or "en_US", "1" if auto_click else "0", _dock_icon(root, directory),
                                         "1" if choose_locale else "0"],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def wait_for_start(self, *, timeout: float = 1800) -> str | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.action.exists():
                try:
                    value = json.loads(self.action.read_bytes())
                finally:
                    self.action.unlink(missing_ok=True)
                if isinstance(value, dict) and value.get("action") == "start" and value.get("locale") in LOCALES:
                    return value["locale"]
            if self.process.poll() is not None:
                return None
            time.sleep(0.1)
        self.process.terminate()
        return None

    def event(self, phase: str, **fields: object) -> None:
        value = {"phase": phase, "command": self.command, **fields}
        encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=True)
        temporary = self.state.with_suffix(".tmp")
        with temporary.open("x", encoding="utf-8") as stream:
            os.chmod(temporary, 0o600)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.state)

    def close(self, success: bool, error_code: str | None = None) -> None:
        try:
            self.event("complete" if success else "failed", error_code=error_code,
                       reason=getattr(self, "failure_message", None))
            self.process.wait(timeout=6)
        except (OSError, subprocess.TimeoutExpired):
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        finally:
            self.directory.cleanup()

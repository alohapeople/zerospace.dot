"""Short-lived AppKit presentation for the authenticated external installer."""
from __future__ import annotations

import json
import os
import pkgutil
from pathlib import Path
import stat
import subprocess
import tempfile
import time

try:
    from .audio_plan import LOCALES
except ModuleNotFoundError as exc:
    if exc.name != "installer.audio_plan":
        raise
    from zerospace_asr.audio_plan import LOCALES


LANGUAGE_NAMES = {
    "en_US": "English (United States)", "en_GB": "English (United Kingdom)", "es_ES": "Spanish (Spain)",
    "es_MX": "Spanish (Mexico)", "es_US": "Spanish (United States)", "fr_FR": "French (France)",
    "de_DE": "German (Germany)", "it_IT": "Italian (Italy)", "pt_BR": "Portuguese (Brazil)",
    "pt_PT": "Portuguese (Portugal)", "ja_JP": "Japanese (Japan)", "ko_KR": "Korean (South Korea)",
    "zh_CN": "Chinese, Simplified (China)", "zh_TW": "Chinese, Traditional (Taiwan)",
    "zh_HK": "Chinese, Traditional (Hong Kong)", "yue_CN": "Cantonese (China)",
    "en_CA": "English (Canada)", "en_AU": "English (Australia)", "en_IE": "English (Ireland)",
    "en_IN": "English (India)", "en_NZ": "English (New Zealand)", "en_SG": "English (Singapore)",
    "en_ZA": "English (South Africa)", "es_CL": "Spanish (Chile)", "fr_CA": "French (Canada)",
    "fr_BE": "French (Belgium)", "fr_CH": "French (Switzerland)", "de_AT": "German (Austria)",
    "de_CH": "German (Switzerland)", "it_CH": "Italian (Switzerland)",
}


SCRIPT = r'''
ObjC.import('Cocoa');
function run(argv) {
    var statePath = argv[0], actionPath = argv[2], mode = argv[3], initialLocale = argv[4], autoClick = argv[5] === '1';
    var app = $.NSApplication.sharedApplication;
    app.setActivationPolicy($.NSApplicationActivationPolicyRegular);
    app.setApplicationIconImage($.NSWorkspace.sharedWorkspace.iconForFileType($('app')));
    if (argv[6]) {
        var icon = $.NSImage.alloc.initWithContentsOfFile($(argv[6]));
        if (icon && icon.isValid) app.setApplicationIconImage(icon);
    }
    var languages = JSON.parse(argv[8]);
    var choosing = argv[7] !== '0';
    var margin = 24, width = 360, inner = width - 2 * margin;
    var height = margin + 30 + (choosing ? 14 + 28 : 0) + 14 + 36 + 18 + 32 + margin;
    var window = $.NSWindow.alloc.initWithContentRectStyleMaskBackingDefer(
        $.NSMakeRect(0, 0, width, height), $.NSWindowStyleMaskTitled | $.NSWindowStyleMaskClosable,
        $.NSBackingStoreBuffered, false);
    window.setTitle($('ZeroSpace Installer'));
    window.setReleasedWhenClosed(false);
    var content = window.contentView;
    var cursor = height - margin;
    cursor -= 30;
    var title = $.NSTextField.labelWithString($(mode === 'update' ? 'Update ZeroSpace' : 'Install ZeroSpace'));
    title.setFrame($.NSMakeRect(margin, cursor, inner, 30));
    title.setFont($.NSFont.systemFontOfSizeWeight(22, $.NSFontWeightSemibold));
    content.addSubview(title);
    var language = $.NSPopUpButton.alloc.initWithFramePullsDown($.NSMakeRect(margin, 0, inner, 28), false);
    var placeholder = 'Select a language\u2026';
    language.addItemWithTitle($(placeholder));
    var codeByTitle = {};
    languages.forEach(function(entry) {
        language.addItemWithTitle($(entry[1]));
        codeByTitle[entry[1]] = entry[0];
    });
    var preselected = languages.filter(function(entry) {return entry[0] === initialLocale;})[0];
    if (preselected) language.selectItemWithTitle($(preselected[1])); else language.selectItemAtIndex(0);
    language.setAccessibilityLabel($('Language'));
    if (choosing) {
        cursor -= 14 + 28;
        language.setFrame($.NSMakeRect(margin, cursor, inner, 28));
        content.addSubview(language);
    }
    cursor -= 14 + 36;
    var status = $.NSTextField.wrappingLabelWithString($(mode === 'update' ? 'Ready to update.' :
        (preselected ? 'Ready to install.' : 'Select a language to install.')));
    status.setFrame($.NSMakeRect(margin, cursor, inner, 36));
    status.setFont($.NSFont.systemFontOfSize(13));
    content.addSubview(status);
    cursor -= 18;
    var progress = $.NSProgressIndicator.alloc.initWithFrame($.NSMakeRect(margin, cursor + 4, inner, 10));
    progress.setStyle($.NSProgressIndicatorStyleBar);
    progress.setAccessibilityLabel($(mode === 'update' ? 'Update progress' : 'Installation progress'));
    progress.setIndeterminate(true);progress.setHidden(true);
    content.addSubview(progress);
    var started = false;
    var action;
    function refreshAction() {
        var ready = !started && (!choosing || language.indexOfSelectedItem > 0);
        action.setEnabled(ready);
        action.setKeyEquivalent($(ready ? '\r' : ''));
        // JXA turns null into NSNull, which crashes the window on its next layout. $() is nil.
        action.setBezelColor(ready ? $.NSColor.systemBlueColor : $());
    }
    ObjC.registerSubclass({name: 'ZSExternalInstallerActions', superclass: 'NSObject', methods: {
        'start:': {types: ['void', ['id']], implementation: function(sender) {
            if (started) return;
            var locale = choosing ? codeByTitle[ObjC.unwrap(language.titleOfSelectedItem)] : (initialLocale || 'en_US');
            if (!locale) return;
            var payload = $(JSON.stringify({action: 'start', locale: locale}));
            if (!payload.writeToFileAtomicallyEncodingError($(actionPath), true, $.NSUTF8StringEncoding, null)) return;
            started = true;
            refreshAction();language.setEnabled(false);
            status.setStringValue($('Checking this Mac\u2026'));
            progress.setHidden(false);progress.setIndeterminate(true);progress.startAnimation(null);
        }},
        'languageChanged:': {types: ['void', ['id']], implementation: function(sender) {
            status.setStringValue($(language.indexOfSelectedItem > 0 ? 'Ready to install.' : 'Select a language to install.'));
            refreshAction();
        }}
    }});
    var handler = $.ZSExternalInstallerActions.alloc.init;
    language.setTarget(handler);
    language.setAction('languageChanged:');
    action = $.NSButton.buttonWithTitleTargetAction($(mode === 'update' ? 'Update' : 'Install'), handler, 'start:');
    action.setFrame($.NSMakeRect(width - margin - 110, margin, 110, 32));
    content.addSubview(action);
    refreshAction();
    if (autoClick && choosing && !preselected) {
        language.selectItemWithTitle($('English (United States)'));
        refreshAction();
    }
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
                        'Installation could not be completed. Please try again.';
                    status.setStringValue($(text));
                    if (phase === 'retryable') {
                        started = false;action.setTitle($('Retry'));language.setEnabled(true);refreshAction();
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


def _png_icon(data: bytes) -> bytes:
    """Return the bytes only when they form a bounded PNG image."""
    if (len(data) < 24 or len(data) > 16 * 1024 * 1024 or data[:8] != b"\x89PNG\r\n\x1a\n"
            or data[12:16] != b"IHDR" or any(not 0 < int.from_bytes(data[i:i + 4], "big") <= 4096 for i in (16, 20))):
        return b""
    return data


def _override_icon(root: Path) -> bytes:
    """Read the optional user override, rejecting links and oversized files."""
    path = root / "config/dock-icon.png"
    try:
        if any(parent.is_symlink() for parent in path.parents):
            return b""
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024 * 1024:
                return b""
            return _png_icon(stream.read(16 * 1024 * 1024 + 1))
    except OSError:
        return b""


def _dock_icon(root: Path, directory: Path) -> str:
    """Use the user's override when valid, otherwise the icon shipped with the installer."""
    data = _override_icon(root) or _png_icon(pkgutil.get_data(__package__, "dock-icon.png") or b"")
    if not data:
        return ""
    copied = directory / "dock-icon.png"
    copied.write_bytes(data)
    return str(copied)


assert set(LANGUAGE_NAMES) == set(LOCALES)


class Presentation:
    def __init__(self, root: Path, command: str, initial_locale: str | None = None, *, auto_click: bool = False, choose_locale: bool | None = None) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix=".ZeroSpace.gui.", dir=root.parent)
        directory = Path(self.directory.name)
        self.state = directory / "state.json"
        self.action = directory / "action.json"
        script = directory / "installer-ui.js"
        script.write_text(SCRIPT, encoding="utf-8")
        languages = json.dumps([[code, name] for code, name in LANGUAGE_NAMES.items()])
        os.chmod(script, 0o600)
        self.log = root / "logs/installer.log"
        self.command = command
        if choose_locale is None:
            choose_locale = command == "install"
        self.process = subprocess.Popen(["/usr/bin/osascript", "-l", "JavaScript", str(script), str(self.state), str(self.log),
                                         str(self.action), command, initial_locale or "", "1" if auto_click else "0", _dock_icon(root, directory),
                                         "1" if choose_locale else "0", languages],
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

// The only receiver of this process's stdout is the private ZeroSpace credential writer.
ObjC.import('Cocoa');
function run(argv) {
    var login = argv[0] === 'login';
    var app = $.NSApplication.sharedApplication;
    app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
    var menu = $.NSMenu.alloc.initWithTitle($('Main'));
    var edit = $.NSMenu.alloc.initWithTitle($('Edit'));
    edit.addItemWithTitleActionKeyEquivalent($('Paste'), 'paste:', $('v'));
    var item = menu.addItemWithTitleActionKeyEquivalent($('Edit'), null, $(''));
    item.setSubmenu(edit);
    app.setMainMenu(menu);
    var alert = $.NSAlert.alloc.init;
    alert.setMessageText($(login ? 'Save a login' : 'Save an API key'));
    alert.setInformativeText($(argv[5] || argv[4] || "The secret stays in this Mac's local Keychain."));
    alert.addButtonWithTitle($('Save'));
    alert.addButtonWithTitle($('Cancel'));
    var view = $.NSView.alloc.initWithFrame($.NSMakeRect(0, 0, 420, 120));
    function field(label, y, secure, value) {
        var caption = $.NSTextField.labelWithString($(label));
        caption.setFrame($.NSMakeRect(0, y, 144, 24));
        view.addSubview(caption);
        var type = secure ? $.NSSecureTextField : $.NSTextField;
        var input = type.alloc.initWithFrame($.NSMakeRect(150, y, 270, 24));
        input.setAccessibilityLabel($(label));
        input.setStringValue($(value));
        view.addSubview(input);
        return input;
    }
    var url = field('URL (optional)', login ? 80 : 44, false, argv[2]);
    var identity = field(login ? 'Username (optional)' : 'Name', login ? 44 : 80, false, login ? argv[3] : argv[1]);
    var secret = field(login ? 'Password' : 'API key', 8, true, '');
    alert.setAccessoryView(view);
    app.activateIgnoringOtherApps(true);
    if (alert.runModal !== $.NSAlertFirstButtonReturn) return '{}';
    return JSON.stringify({url: ObjC.unwrap(url.stringValue), identity: ObjC.unwrap(identity.stringValue),
                           secret: ObjC.unwrap(secret.stringValue)});
}

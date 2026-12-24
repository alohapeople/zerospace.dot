// The only receiver of this process's stdout is the private ZeroSpace credential writer.
ObjC.import('Cocoa');
function run(argv) {
    var login = argv[0] === 'login';
    var app = $.NSApplication.sharedApplication;
    // Background process: no Dock icon while the form is open.
    app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);

    var menu = $.NSMenu.alloc.initWithTitle($('Main'));
    var edit = $.NSMenu.alloc.initWithTitle($('Edit'));
    [['Undo', 'undo:', 'z'], ['Redo', 'redo:', 'Z'], ['-'], ['Cut', 'cut:', 'x'], ['Copy', 'copy:', 'c'],
     ['Paste', 'paste:', 'v'], ['Select All', 'selectAll:', 'a']].forEach(function(entry) {
        if (entry[0] === '-') edit.addItem($.NSMenuItem.separatorItem);
        else edit.addItemWithTitleActionKeyEquivalent($(entry[0]), entry[1], $(entry[2]));
    });
    var item = menu.addItemWithTitleActionKeyEquivalent($('Edit'), null, $(''));
    item.setSubmenu(edit);
    app.setMainMenu(menu);

    var margin = 20, width = 460, labelWidth = 130, fieldX = margin + labelWidth + 6, fieldWidth = width - fieldX - margin;
    var rowHeight = 24, rowGap = 10, descriptionHeight = 54;
    var errorText = argv[5] || '';
    var errorHeight = errorText ? 20 + rowGap : 0;
    // A login asks for URL, username and password. An API key only asks for the key,
    // plus its name when the agent did not provide one.
    var rows = login ? 3 : (argv[1] ? 1 : 2);
    var height = margin + 32 + 16 + rows * (rowHeight + rowGap) + descriptionHeight + rowGap + errorHeight + margin;
    var window = $.NSWindow.alloc.initWithContentRectStyleMaskBackingDefer(
        $.NSMakeRect(0, 0, width, height), $.NSWindowStyleMaskTitled | $.NSWindowStyleMaskClosable,
        $.NSBackingStoreBuffered, false);
    window.setTitle($(login ? 'Save a login' : 'Save an API key'));
    window.setReleasedWhenClosed(false);
    var content = window.contentView;
    var cursor = height - margin;

    var description = $.NSTextField.alloc.initWithFrame($.NSMakeRect(margin, cursor - descriptionHeight, width - 2 * margin, descriptionHeight));
    description.setStringValue($(argv[4] || "The secret stays in this Mac's local Keychain."));
    description.setEditable(true);
    description.setBezeled(true);
    description.setAccessibilityLabel($('Description'));
    description.cell.setWraps(true);
    description.cell.setScrollable(false);
    content.addSubview(description);
    cursor -= descriptionHeight + rowGap;

    if (errorText) {
        var error = $.NSTextField.labelWithString($(errorText));
        error.setTextColor($.NSColor.systemRedColor);
        error.setFrame($.NSMakeRect(margin, cursor - 20, width - 2 * margin, 20));
        content.addSubview(error);
        cursor -= 20 + rowGap;
    }

    function field(label, secure, value) {
        cursor -= rowHeight;
        var caption = $.NSTextField.labelWithString($(label));
        caption.setFrame($.NSMakeRect(margin, cursor, labelWidth, rowHeight));
        content.addSubview(caption);
        var type = secure ? $.NSSecureTextField : $.NSTextField;
        var input = type.alloc.initWithFrame($.NSMakeRect(fieldX, cursor, fieldWidth, rowHeight));
        input.setAccessibilityLabel($(label));
        input.setStringValue($(value));
        content.addSubview(input);
        cursor -= rowGap;
        return input;
    }
    var url = {stringValue: $(argv[2])};
    var identity = {stringValue: $(login ? argv[3] : argv[1])};
    if (login) {
        url = field('URL (optional)', false, argv[2]);
        identity = field('Username (optional)', false, argv[3]);
    } else if (!argv[1]) {
        identity = field('Name', false, '');
    }
    var secret = field(login ? 'Password' : 'API key', true, '');

    ObjC.registerSubclass({name: 'ZSCredentialFormActions', superclass: 'NSObject', methods: {
        'save:': {types: ['void', ['id']], implementation: function(sender) {app.stopModalWithCode(1);}},
        'cancel:': {types: ['void', ['id']], implementation: function(sender) {app.stopModalWithCode(0);}}
    }});
    var handler = $.ZSCredentialFormActions.alloc.init;
    var save = $.NSButton.buttonWithTitleTargetAction($('Save'), handler, 'save:');
    save.setFrame($.NSMakeRect(width - margin - 90, margin, 90, 32));
    save.setKeyEquivalent($('\r'));
    content.addSubview(save);
    var cancel = $.NSButton.buttonWithTitleTargetAction($('Cancel'), handler, 'cancel:');
    cancel.setFrame($.NSMakeRect(width - margin - 90 - 8 - 90, margin, 90, 32));
    cancel.setKeyEquivalent($('\u001b'));
    content.addSubview(cancel);

    window.center;
    window.makeKeyAndOrderFront(null);
    window.makeFirstResponder(secret);
    app.activateIgnoringOtherApps(true);
    var code = app.runModalForWindow(window);
    window.orderOut(null);
    if (Number(code) !== 1) return '{}';
    return JSON.stringify({url: ObjC.unwrap(url.stringValue), identity: ObjC.unwrap(identity.stringValue),
                           secret: ObjC.unwrap(secret.stringValue)});
}

// Native Mail reads and folder/flag operations.
function compose(p) {
    if (!["read", "flag", "move"].includes(p.action)) throw Error("invalid_mail_action");
    if (!p.account) throw Error("account_required");
    const mail = Application("Mail");
    function one(items, code) {
        if (items.length !== 1) throw Error(code);
        return items[0];
    }
    function accountFor(id) {
        if (id && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id)) {
            const account = mail.accounts.byId(id.toUpperCase());
            if (account.exists() && account.enabled()) return account;
        }
        const accounts = mail.accounts().filter(a => a.enabled());
        return one(accounts.filter(a => a.id().toLowerCase() === id.toLowerCase() || (p.action === "read" && a.name() === id)), "account_unresolved");
    }
    function mailbox(acc, path) {
        if (!Array.isArray(path) || !path.length) throw Error("mailbox_required");
        if (path.length > 1) {
            const flat = acc.mailboxes.whose({name:path.join("/")})();
            if (flat.length) return one(flat, "mailbox_unresolved");
        }
        let boxes = acc.mailboxes, box;
        for (const [index, name] of path.entries()) {
            const matches = boxes.whose({name})();
            if (p.action === "read" && !matches.length && index === 0 && path.length > 1 && /^\[[^\]]+\]$/.test(name)) continue;
            box = one(matches, "mailbox_unresolved");
            boxes = box.mailboxes;
        }
        return box;
    }
    function normalizeId(value) { return String(value || "").trim().replace(/^<|>$/g,"").toLowerCase(); }
    function originalMessage(acc, locator = p.original) {
        const box = mailbox(acc,locator.path);
        const message = box.messages.byId(Number(locator.id));
        if (!message.exists()) throw Error("original_not_found");
        if (normalizeId(message.messageId()) !== normalizeId(locator.message_id))
            throw Error("original_message_changed");
        return message;
    }
    const acc = accountFor(p.account), m = originalMessage(acc);
    if (p.action === "read") {
        if (p.source && p.attachment) {
            const matches = (m.mailAttachments() || []).filter(a => a.name() === p.attachment);
            if (matches.length > 1) throw Error("attachment_missing_or_ambiguous");
            if (matches.length) {
                if (!matches[0].downloaded()) throw Error("attachment_incomplete");
                return {source:m.source(), attachment:{bytes:matches[0].fileSize(), downloaded:true}};
            }
        }
        if (p.source) return {source:m.source()};
        return {subject:m.subject(), sender:m.sender(), body:String(m.content()), headers:m.allHeaders(),
                attachments:(m.mailAttachments() || []).map(a => ({name:a.name(), bytes:a.fileSize(), downloaded:a.downloaded()}))};
    }
    if (p.action === "flag") {
        if (typeof p.flagged !== "boolean") throw Error("invalid_flag");
        // Mail's flag index is -1 for none, 0..6 for a color. Preserve an existing
        // color. The caller independently checks the exact copy in the Mail index.
        const color = m.flagIndex();
        if (!Number.isInteger(color) || color < -1 || color > 6) throw Error("flag_state_unavailable");
        if ((color >= 0) !== p.flagged) m.flagIndex = p.flagged ? 0 : -1;
        return {status:"flag_requested"};
    }
    if (JSON.stringify(p.original.path) === JSON.stringify(p.destination)) throw Error("same_mailbox");
    const destination = mailbox(acc,p.destination);
    mail.move(m,{to:destination});
    return {status:"moved"};
}

function mailResponse(request) {
    try { return JSON.stringify({ok:true, result:compose(request)}); }
    catch (error) {
        const message = String(error.detail || error.message);
        const native = error.errorNumber === -1743 ? "mail_access_required" :
            error.errorNumber === -1712 ? "timeout" : "native_script_error";
        const result = {ok:false, error:/^[a-z_]+$/.test(error.message) ? error.message : native, message};
        if (Number.isInteger(error.errorNumber)) result.code = error.errorNumber;
        return JSON.stringify(result);
    }
}

mailResponse(request);

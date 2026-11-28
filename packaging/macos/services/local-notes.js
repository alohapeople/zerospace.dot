// Fixed Notes recipe executed inside ZeroSpace via OSAKit, not osascript in the agent host.
function execute(q) {
    const app = Application('Notes');
    const fail = error => ({ok:false,error});
    const containers = [];
    function collect(folders, account, depth) {
        if (depth > 20 || containers.length > 1000) throw Error('folder_limit');
        for (const folder of folders()) {
            containers.push({id:folder.id(),title:folder.name(),source:account.name(),account_id:account.id(),writable:null});
            collect(folder.folders, account, depth+1);
        }
    }
    if (q.operation === 'containers') {
        for (const account of app.accounts()) collect(account.folders,account,0);
        return {ok:true,containers,system_default:app.defaultAccount().defaultFolder().id()};
    }
    if (!Array.isArray(q.container_ids) || !q.container_ids.length) return fail('container_not_selected_or_available');
    function row(note, body) {
        const locked = note.passwordProtected();
        const value = {id:note.id(),title:note.name(),container_id:note.container().id(),locked,modified:String(note.modificationDate()),attachments:[]};
        if (!locked) {
            value.attachments=note.attachments().map(a=>({id:a.id(),name:a.name()}));
            if (body) value.body=note.body();
        }
        return value;
    }
    if (q.operation === 'list') {
        const items=[], query=(q.query||'').toLocaleLowerCase();
        for (const id of q.container_ids) {
            const folder=app.folders.byId(id);
            // One Apple Event for all titles in a folder. Materialize details only for matches.
            const titles=folder.notes.name();
            for (let index=0;index<titles.length;index++) {
                if (!query || titles[index].toLocaleLowerCase().includes(query)) items.push(row(folder.notes[index],false));
                if (items.length>1000) return fail('query_too_broad');
            }
        }
        return {ok:true,items};
    }
    let note;
    if (q.operation !== 'create') {
        if (typeof q.id !== 'string') return fail('item_id_required');
        note=app.notes.byId(q.id);
        if (!note.exists()) return fail('item_not_found');
        if (!q.container_ids.includes(note.container().id())) return fail('container_not_selected');
        if (q.operation === 'get') return {ok:true,item:row(note,true)};
        if (note.passwordProtected()) return fail('note_locked');
    }
    if (q.operation === 'delete') {app.delete(note);return {ok:true,deleted:q.id};}
    const fields=q.fields||{};
    if (Object.keys(fields).some(k=>!['body'].includes(k)) || (fields.body !== undefined && typeof fields.body !== 'string')) return fail('unsupported_field');
    if (q.operation === 'create') {
        if (!q.container_ids.includes(q.container_id)) return fail('container_not_selected');
        if (!fields.body) return fail('body_required');
        const folder=app.folders.byId(q.container_id);
        if (q.absent_title) {
            for (const id of q.search_container_ids || q.container_ids) {
                if (app.folders.byId(id).notes.name().some(title=>title === q.absent_title)) return fail('note_changed');
            }
        }
        note=app.Note({body:fields.body});folder.notes.push(note);
    } else if (q.operation === 'update') {
        // Replacing HTML could lose embedded files. Never silently destroy them.
        if (note.attachments().length && fields.body !== undefined) return fail('note_has_attachments');
        if (q.expected_body !== undefined && (note.body() !== q.expected_body || String(note.modificationDate()) !== q.expected_modified)) return fail('note_changed');
        if (fields.body !== undefined) note.body=fields.body;
    } else return fail('unsupported_operation');
    return {ok:true,item:row(note,true)};
}
JSON.stringify(execute(request));

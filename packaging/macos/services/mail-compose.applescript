use framework "Foundation"
use scripting additions

-- The caller supplies JSON as an Apple Event argument, never as script source.
on run argv
    return executeRecipe(item 1 of argv)
end run

on executeRecipe(rawJSON)
    set phaseName to "validate"
    try
        set inputData to (current application's NSString's stringWithString:rawJSON)'s dataUsingEncoding:4
        set requestData to current application's NSJSONSerialization's JSONObjectWithData:inputData options:0 |error|:(missing value)
        set actionName to my textField(requestData, "recipe")
        if actionName is not in {"senders", "new", "reply", "reply-all", "forward", "send-saved", "retire"} then error "Unsupported Mail recipe." number -1708
        set timeoutValue to my requiredField(requestData, "timeout") as integer
        if timeoutValue < 1 or timeoutValue > 35 then error "Mail timeout must be between 1 and 35 seconds." number -50
        set phaseName to "account"
        if not (application id "com.apple.mail" is running) then error "Apple Mail is not running." number -600
        return my jsonReply({|ok|:true, |result|:my mailOperation(requestData, actionName, timeoutValue)})
    on error errorText number errorNumber
        return my jsonReply({|ok|:false, |error|:my errorCode(errorNumber), |phase|:phaseName, |code|:errorNumber, |message|:errorText})
    end try
end executeRecipe

on errorCode(errorNumber)
    if errorNumber is -1743 then return "mail_access_required"
    if errorNumber is -1712 then return "native_timeout"
    if errorNumber is -600 then return "mail_not_available"
    return "native_script_error"
end errorCode

on requiredField(dictionary, keyName)
    set value to dictionary's objectForKey:keyName
    if value is missing value then error ("Missing field: " & keyName) number -50
    return value
end requiredField

on textField(dictionary, keyName)
    return my requiredField(dictionary, keyName) as text
end textField

on jsonReply(reply)
    -- mailOperation returns the error record directly to retain its precise phase.
    if (|ok| of reply) and class of (|result| of reply) is record then
        set value to |result| of reply
        try
            if (|ok| of value) is false then set reply to value
        end try
    end if
    set jsonData to current application's NSJSONSerialization's dataWithJSONObject:reply options:0 |error|:(missing value)
    return (current application's NSString's alloc()'s initWithData:jsonData encoding:4) as text
end jsonReply

on sameIgnoringCase(firstValue, secondValue)
    ignoring case
        return firstValue is secondValue
    end ignoring
end sameIgnoringCase

on includesValue(available, wanted)
    ignoring case
        return wanted is in available
    end ignoring
end includesValue

on getAccount(accountId)
    set nativeId to ((current application's NSString's stringWithString:accountId)'s uppercaseString()) as text
    tell application id "com.apple.mail"
        set accountRef to account id nativeId
        if not (exists accountRef) then error "Mail account was not found." number -1728
        if not (enabled of accountRef) then error "Mail account is disabled." number -50
        return accountRef
    end tell
end getAccount

on addressesOf(messageRef)
    tell application id "com.apple.mail" to return {address of every to recipient of messageRef, address of every cc recipient of messageRef, address of every bcc recipient of messageRef}
end addressesOf

on originalMessage(accountRef, locator)
    set pathParts to my requiredField(locator, "path") as list
    set rowId to my requiredField(locator, "id") as integer
    set exactRFC to my textField(locator, "message_id")
    tell application id "com.apple.mail"
        set boxRef to accountRef
        if (count pathParts) is greater than 1 then
            set {previousDelimiters, AppleScript's text item delimiters} to {AppleScript's text item delimiters, "/"}
            set flatName to pathParts as text
            set AppleScript's text item delimiters to previousDelimiters
            set flatBox to mailbox flatName of accountRef
            if exists flatBox then set boxRef to flatBox
        end if
        if boxRef is accountRef then
            repeat with partName in pathParts
                set boxRef to mailbox (contents of partName) of boxRef
            end repeat
        end if
        set m to «class mssg» id rowId of boxRef
        set actualRFC to message id of m as text
        if not my sameIgnoringCase(actualRFC, exactRFC) and not my sameIgnoringCase(actualRFC, "<" & exactRFC & ">") then error "The indexed Message-ID changed." number -1728
        return m
    end tell
end originalMessage

on exactDraft(accountRef, locator, expectedSubject)
    set m to my originalMessage(accountRef, locator)
    set rowId to my requiredField(locator, "id") as integer
    tell application id "com.apple.mail"
        if subject of m is not expectedSubject then error "The indexed draft subject changed." number -1728
        -- A custom mailbox can use the same translated name as the special Drafts folder.
        set systemMatches to every message of drafts mailbox whose id is rowId
        if (count systemMatches) is not 1 then error "The message is not an exact system Drafts copy." number -1728
        set systemCopy to item 1 of systemMatches
        if id of account of mailbox of systemCopy is not id of accountRef or message id of systemCopy is not message id of m then error "The Drafts account or Message-ID changed." number -1728
        return m
    end tell
end exactDraft

on foldedBody(value)
    set nativeString to current application's NSString's stringWithString:value
    set nativeString to nativeString's stringByReplacingOccurrencesOfString:(character id 65532) withString:""
    set wordList to nativeString's componentsSeparatedByCharactersInSet:(current application's NSCharacterSet's whitespaceAndNewlineCharacterSet())
    set filtered to wordList's filteredArrayUsingPredicate:(current application's NSPredicate's predicateWithFormat:"length > 0")
    return (filtered's componentsJoinedByString:" ") as text
end foldedBody

on composerMatches(d, expectedSubject, expectedFrom, expectedAddresses, expectedBody)
    tell application id "com.apple.mail"
        return (subject of d is expectedSubject) and my sameIgnoringCase(extract address from (sender of d), expectedFrom) and my sameIgnoringCase(my addressesOf(d), expectedAddresses) and my foldedBody(content of d as text) is expectedBody
    end tell
end composerMatches

on mailOperation(q, actionName, timeoutValue)
    set phaseName to "account"
    try
        with timeout of timeoutValue seconds
        if actionName is "senders" then
            set requested to my requiredField(q, "accounts") as list
            set results to {}
            tell application id "com.apple.mail"
                repeat with wantedId in requested
                    try
                        set acc to my getAccount(contents of wantedId)
                        set end of results to {|id|:id of acc, |name|:name of acc, |addresses|:email addresses of acc}
                    on error errorText number errorNumber
                        if errorNumber is not in {-1728, -50} then error errorText number errorNumber
                    end try
                end repeat
            end tell
            return {|accounts|:results}
        end if
        set accountId to my textField(q, "account")
        set expectedSubject to my textField(q, "subject")
        set expectedFrom to my textField(q, "from")
        set accountRef to my getAccount(accountId)
        set locator to q's objectForKey:"original"
        tell application id "com.apple.mail"
            ignoring case
                if expectedFrom is not in (email addresses of accountRef) then error "From is not an address of the selected Mail account." number -50
            end ignoring
            if actionName is in {"retire", "send-saved"} then
                set phaseName to "original"
                set stored to my exactDraft(accountRef, locator, expectedSubject)
                if not my sameIgnoringCase(extract address from (sender of stored), expectedFrom) then error "The draft's From address changed." number -1728
                if actionName is "retire" then
                    set phaseName to "retire"
                    delete stored
                    return {|status|:"discard_requested", |from|:expectedFrom, |subject|:expectedSubject}
                end if
                set expectedAddresses to {my requiredField(q, "to") as list, my requiredField(q, "cc") as list, my requiredField(q, "bcc") as list}
                if not my sameIgnoringCase(my addressesOf(stored), expectedAddresses) then error "The draft's recipients changed." number -1728
                set expectedBody to my foldedBody(content of stored as text)
                set phaseName to "prepare"
                set candidates to {}
                repeat with candidate in (every outgoing message whose subject is expectedSubject)
                    if my composerMatches(candidate, expectedSubject, expectedFrom, expectedAddresses, expectedBody) then set end of candidates to contents of candidate
                end repeat
                if (count candidates) is 0 then
                    open stored
                    repeat with candidate in (every outgoing message whose subject is expectedSubject)
                        if my composerMatches(candidate, expectedSubject, expectedFrom, expectedAddresses, expectedBody) then set end of candidates to contents of candidate
                    end repeat
                end if
                if (count candidates) is not 1 then error "A single matching draft composer could not be verified." number -1728
                set d to item 1 of candidates
            else
                set bodyText to my textField(q, "body")
                if actionName is not "new" then
                    set phaseName to "original"
                    set original to my originalMessage(accountRef, locator)
                end if
                set phaseName to "compose"
                set previousIds to id of every outgoing message
                if actionName is "new" then
                    set d to make new outgoing message with properties {visible:false, sender:expectedFrom, subject:expectedSubject, content:bodyText}
                else if actionName is "reply" then
                    set d to reply original without opening window
                else if actionName is "reply-all" then
                    set d to reply original with reply to all without opening window
                else
                    set d to forward original without opening window
                end if
                if (id of d) is in previousIds then error "Mail reused an existing composer." number -1728
                set phaseName to "prepare"
                set sender of d to expectedFrom
                if actionName is "forward" then
                    set content of d to bodyText & linefeed & linefeed & (content of original as text)
                else if actionName is not "new" then
                    set content of d to bodyText
                end if
                repeat with a in my requiredField(q, "to") as list
                    set a to contents of a
                    if not my includesValue(address of every to recipient of d, a) then tell d to make new to recipient at end of to recipients with properties {address:a}
                end repeat
                repeat with a in my requiredField(q, "cc") as list
                    set a to contents of a
                    if not my includesValue(address of every cc recipient of d, a) then tell d to make new cc recipient at end of cc recipients with properties {address:a}
                end repeat
                repeat with a in my requiredField(q, "bcc") as list
                    set a to contents of a
                    if not my includesValue(address of every bcc recipient of d, a) then tell d to make new bcc recipient at end of bcc recipients with properties {address:a}
                end repeat
                set phaseName to "attach"
                set paths to my requiredField(q, "attachments") as list
                tell content of d
                    repeat while (count attachments) > 0
                        delete first attachment
                    end repeat
                    repeat with attachmentPath in paths
                        make new attachment with properties {file name:(POSIX file (contents of attachmentPath))} at after the last paragraph
                    end repeat
                end tell
                set attachmentDeadline to (current date) + 15
                repeat while (count of attachments of content of d) < (count paths)
                    if (current date) ≥ attachmentDeadline then exit repeat
                    delay 0.25
                end repeat
                if (count of attachments of content of d) is not (count paths) then error "The composer attachment count differs from the requested files." number -50
            end if
            set phaseName to "prepare"
            if not my sameIgnoringCase(extract address from (sender of d), expectedFrom) then error "Mail selected a different From address." number -50
            set {toList, ccList, bccList} to my addressesOf(d)
            if (count toList) is 0 then error "A To recipient is required." number -50
            set finalSubject to subject of d
            set statusName to "saved"
            if actionName is "send-saved" or (my requiredField(q, "send") as boolean) then
                set phaseName to "send"
                if not (send d) then error "Mail did not accept the send command." number -10000
                set statusName to "accepted"
            else
                set phaseName to "save"
                save d
            end if
            return {|status|:statusName, |from|:expectedFrom, |subject|:finalSubject, |to|:toList, |cc|:ccList, |bcc|:bccList}
        end tell
        end timeout
    on error errorText number errorNumber
        return {|ok|:false, |error|:my errorCode(errorNumber), |phase|:phaseName, |code|:errorNumber, |message|:errorText}
    end try
end mailOperation

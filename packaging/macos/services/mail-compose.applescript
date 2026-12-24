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
        if actionName is not in {"senders", "retire"} then error "Unsupported Mail recipe." number -1708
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
    if errorNumber is -27001 then return "draft_version_changed"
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

on getAccount(accountId)
    set nativeId to ((current application's NSString's stringWithString:accountId)'s uppercaseString()) as text
    tell application id "com.apple.mail"
        set accountRef to account id nativeId
        if not (exists accountRef) then error "Mail account was not found." number -1728
        if not (enabled of accountRef) then error "Mail account is disabled." number -50
        return accountRef
    end tell
end getAccount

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

on exactDraft(accountRef, locator)
    set expectedSubject to my textField(locator, "subject")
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

on reviewedSource(draftRef, locator)
    set expectedHash to my textField(locator, "sha256")
    tell application id "com.apple.mail" to set liveSource to source of draftRef
    if liveSource is missing value then error "Cannot verify the complete draft." number -27001
    set actualHash to current application's ZSMailReview's sourceDigest:liveSource
    if actualHash is missing value or not ((actualHash's isEqualToString:expectedHash) as boolean) then error "The complete draft differs from the reviewed MIME." number -27001
    return liveSource
end reviewedSource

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
        set expectedFrom to my textField(q, "from")
        set accountRef to my getAccount(accountId)
        set locator to q's objectForKey:"original"
        tell application id "com.apple.mail"
            ignoring case
                if expectedFrom is not in (email addresses of accountRef) then error "From is not an address of the selected Mail account." number -50
            end ignoring
            set phaseName to "original"
            set stored to my exactDraft(accountRef, locator)
            if not my sameIgnoringCase(extract address from (sender of stored), expectedFrom) then error "The draft's From address changed." number -1728
            set rowId to my requiredField(locator, "id") as integer
            set oldRFC to message id of stored
            set boxRef to mailbox of stored
            set oldSource to my reviewedSource(stored, locator)
            set survivor to q's objectForKey:"replacement"
            if survivor is not missing value then
                set kept to my exactDraft(accountRef, survivor)
                if id of kept is rowId then error "The replacement is not distinct." number -27001
                my reviewedSource(kept, survivor)
            end if
            set phaseName to "retire"
            -- Keep the original object and version in Mail's delete event; never fall back
            -- to a row-only delete if this filter cannot be evaluated by the provider.
            considering case, diacriticals, hyphens, punctuation and white space
                delete (every message of boxRef whose id is rowId and message id is oldRFC and source is oldSource)
            end considering
            return {|status|:"discard_requested"}
        end tell
        end timeout
    on error errorText number errorNumber
        return {|ok|:false, |error|:my errorCode(errorNumber), |phase|:phaseName, |code|:errorNumber, |message|:errorText}
    end try
end mailOperation

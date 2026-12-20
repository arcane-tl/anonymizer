-- Anonymizer droplet: options window after drop (ASObjC + AppKit).
-- Mode + output style/format on main panel; Templates… opens a native
-- AppKit Templates panel (same chrome as options; data via templates-io.sh).
-- Builds with packaging/macos/install-app.sh.

use AppleScript version "2.4"
use framework "Foundation"
use framework "AppKit"
use scripting additions

property modeTitles : {¬
	"Strict - Remove all sensitive data (recommended)", ¬
	"Standard - Remove sensitive personal data", ¬
	"Extract - Keep all the data"}
property modeArgs : {"strict", "standard", "extract"}
property styleTitles : {¬
	"Replace redacted data with stable placeholders", ¬
	"Delete redacted data"}
property styleArgs : {"placeholder", "remove"}
-- Save as: plain tick boxes (md / source / pdf).
property optionsOutMd : true
property optionsOutSource : false
property optionsOutPdf : false
-- More options disclosure (style / fail-native / letterhead)
property optionsMoreOpen : false
-- Modal result for custom options panel buttons (0=cancel, 1=start, 2=lists)
property optionsModalCode : 0
-- "options" | "templates" | "editPack" — which panel owns windowShouldClose_ / stopModal
property currentModalKind : "options"
-- Templates enable list (0=cancel, 1=done, 3=rebuild list after new/delete)
property templatesModalCode : 0
property tmplPacks : missing value
property tmplEnableBoxes : {}
property tmplListPanel : missing value
-- Edit-pack sheet/panel
property editModalCode : 0
property editPackId : ""
property editAllowTV : missing value
property editDenyTV : missing value
property editTitleLabel : missing value
property editTitleField : missing value
property editTitlePencil : missing value
property editDescLabel : missing value
property editDescScroll : missing value
property editDescTV : missing value
property editDescPencil : missing value
property editTitleEditing : false
property editDescEditing : false
property editSaveBtn : missing value
property editCloseBtn : missing value
-- After duplicate, enable the new template on list rebuild
property templatesExtraEnableId : ""
-- Options session: full POSIX paths (mutable add/remove) + optional out dir
property optionsFilePaths : {}
property optionsOutDir : ""
-- Update banner. The release check runs once per process, off the modal thread.
property optionsUpdateStarted : false
property optionsUpdateVersion : ""
property optionsUpdateURL : ""
property optionsUpdateBusy : false
property optionsUpdateStatusLabel : missing value
property optionsUpdateDetailLabel : missing value
property optionsUpdateButton : missing value
property optionsUpdateStrip : missing value
property optionsUpdateFillBox : missing value
property optionsUpdateVersionButton : missing value
property optionsUpdateSuffixLabel : missing value
property optionsUpdateVersionLinked : false
property optionsUpdateBannerY : 0
property optionsUpdateBannerHeight : 0
property optionsPanelRef : missing value
property optionsBannerApplied : false
property optionsContentHeight : 0
property optionsPanelWidth : 500
property optionsUpdateTask : missing value
property optionsUpdateReadHandle : missing value
property optionsUpdateTimer : missing value

on clickOptionsStart_(sender)
	if (count of optionsFilePaths) is 0 then
		display dialog "Add at least one document." & return & return & "Use + under Files to choose PDF, DOCX, or text." buttons {"OK"} default button 1 with icon note with title "Anonymizer"
		return
	end if
	-- Hide while the modal run loop can still paint. do shell script later
	-- blocks AppKit for the whole batch, so a close queued after stopModal
	-- never appears and the panel floats over Review.
	try
		set w to sender's window()
		w's setLevel:0
		w's orderOut_(missing value)
	end try
	try
		current application's NSApp's hide_(missing value)
	end try
	set optionsModalCode to 1
	current application's NSApp's stopModal()
end clickOptionsStart_

on clickOptionsLists_(sender)
	set optionsModalCode to 2
	current application's NSApp's stopModal()
end clickOptionsLists_

on clickOptionsCancel_(sender)
	set optionsModalCode to 0
	current application's NSApp's stopModal()
end clickOptionsCancel_

on clickOptionsAddFiles_(sender)
	-- Multi-select open; merge into optionsFilePaths; rebuild panel (code 4)
	set unsupportedNotice to ""
	try
		set theFiles to choose file with prompt "Add documents" with multiple selections allowed
		set added to normalizeFileList(theFiles)
		repeat with fRef in added
			set pp to filePOSIXPath(fRef)
			if pp ends with "/" then set pp to text 1 thru -2 of pp
			if isSupportedDocumentPath(pp) then
				if not pathListContains(optionsFilePaths, pp) then
					set end of optionsFilePaths to pp
				end if
			else if unsupportedNotice is "" then
				set unsupportedNotice to unsupportedTypeMessage(pp)
			end if
		end repeat
	on error number errNum
		if errNum is -128 then return -- user cancelled
	end try
	if unsupportedNotice is not "" then
		showUnsupportedTypeNotice(unsupportedNotice)
	end if
	set optionsModalCode to 4
	current application's NSApp's stopModal()
end clickOptionsAddFiles_

on clickOptionsRemoveFiles_(sender)
	set n to count of optionsFilePaths
	if n is 0 then return
	if n is 1 then
		set optionsFilePaths to {}
		set optionsModalCode to 4
		current application's NSApp's stopModal()
		return
	end if
	set labels to basenamesFromPaths(optionsFilePaths)
	try
		set chosen to choose from list labels with prompt "Remove file" OK button name "Remove" cancel button name "Cancel" without multiple selections allowed
		if chosen is false then return
		set pick to item 1 of chosen as text
		set newList to {}
		set removed to false
		repeat with i from 1 to n
			set bn to basenameFromPath(item i of optionsFilePaths)
			if (not removed) and (bn is pick) then
				set removed to true
			else
				set end of newList to item i of optionsFilePaths
			end if
		end repeat
		set optionsFilePaths to newList
	on error number errNum
		if errNum is -128 then return
	end try
	set optionsModalCode to 4
	current application's NSApp's stopModal()
end clickOptionsRemoveFiles_

on clickOptionsChooseOutDir_(sender)
	try
		set folderRef to choose folder with prompt "Choose output folder"
		set optionsOutDir to POSIX path of folderRef
		if optionsOutDir ends with "/" then set optionsOutDir to text 1 thru -2 of optionsOutDir
	on error number errNum
		if errNum is -128 then return
	end try
	set optionsModalCode to 4
	current application's NSApp's stopModal()
end clickOptionsChooseOutDir_

on clickOptionsClearOutDir_(sender)
	set optionsOutDir to ""
	set optionsModalCode to 4
	current application's NSApp's stopModal()
end clickOptionsClearOutDir_

on clickOptionsToggleMore_(sender)
	set optionsMoreOpen to not optionsMoreOpen
	set optionsModalCode to 4
	current application's NSApp's stopModal()
end clickOptionsToggleMore_

on joinWithDelimiter(lst, delim)
	-- Explicit join; always reset delimiters to {""} (ASObjC-safe).
	if (count of lst) is 0 then return ""
	set AppleScript's text item delimiters to delim
	set s to lst as text
	set AppleScript's text item delimiters to {""}
	return s
end joinWithDelimiter

on splitByComma(s)
	set AppleScript's text item delimiters to ","
	set parts to text items of s
	set AppleScript's text item delimiters to {""}
	return parts
end splitByComma

on switchStateOn(btnRef)
	try
		if (btnRef's state() as integer) is 1 then return true
		if (btnRef's state() as integer) is (current application's NSControlStateValueOn as integer) then return true
	end try
	return false
end switchStateOn

on clickTemplatesDone_(sender)
	set templatesModalCode to 1
	current application's NSApp's stopModal()
end clickTemplatesDone_

on clickTemplatesCancel_(sender)
	set templatesModalCode to 0
	current application's NSApp's stopModal()
end clickTemplatesCancel_

on clickTemplatesNew_(sender)
	templatesCreateAndEdit()
end clickTemplatesNew_

on clickTemplatesEdit_(sender)
	set idx to 0
	try
		set idx to sender's tag() as integer
	end try
	set tid to packIdAtIndex(idx)
	if tid is "" then return
	showEditPackPanel(tid)
	set templatesModalCode to 3
	current application's NSApp's stopModal()
end clickTemplatesEdit_

on clickTemplatesDuplicate_(sender)
	set idx to 0
	try
		set idx to sender's tag() as integer
	end try
	set tid to packIdAtIndex(idx)
	if tid is "" then return
	try
		set newId to templatesIO("fork " & quoted form of tid)
		set newId to trimWhitespace(newId)
		set templatesExtraEnableId to newId
		set templatesModalCode to 3
		current application's NSApp's stopModal()
	on error errMsg
		display dialog "Could not duplicate template:" & return & return & errMsg buttons {"OK"} default button 1 with icon stop with title "Anonymizer"
	end try
end clickTemplatesDuplicate_

on clickTemplatesDelete_(sender)
	set idx to 0
	try
		set idx to sender's tag() as integer
	end try
	set p to packAtIndex(idx)
	if p is missing value then return
	set isBuiltin to false
	try
		set isBuiltin to (p's objectForKey:"builtin") as boolean
	end try
	if isBuiltin then
		display dialog "Builtin templates cannot be deleted." buttons {"OK"} default button 1 with icon note with title "Anonymizer"
		return
	end if
	set tid to textFromObj(p's objectForKey:"id")
	set ttl to textFromObj(p's objectForKey:"title")
	try
		display dialog "Delete template “" & ttl & "”?" & return & "This cannot be undone." buttons {"Cancel", "Delete"} default button "Cancel" with icon caution with title "Anonymizer"
	on error
		return
	end try
	try
		templatesIO("delete " & quoted form of tid)
		set templatesModalCode to 3
		current application's NSApp's stopModal()
	on error errMsg
		display dialog "Could not delete template:" & return & return & errMsg buttons {"OK"} default button 1 with icon stop with title "Anonymizer"
	end try
end clickTemplatesDelete_

on clickEditSave_(sender)
	editSaveCurrent()
end clickEditSave_

on clickEditClose_(sender)
	set editModalCode to 0
	current application's NSApp's stopModal()
end clickEditClose_

on clickEditTitleLabel_(sender)
	if editTitleEditing then return
	beginTitleEdit()
end clickEditTitleLabel_

on clickEditDescLabel_(sender)
	if editDescEditing then return
	beginDescEdit()
end clickEditDescLabel_

on beginTitleEdit()
	if editTitleField is missing value or editTitleLabel is missing value then return
	try
		endDescEdit()
	end try
	try
		set t to (editTitleLabel's stringValue() as text)
		editTitleField's setStringValue:t
		editTitleLabel's setHidden:true
		editTitleField's setHidden:false
		editTitleField's |window|()'s makeFirstResponder:editTitleField
		editTitleField's selectText:(missing value)
		set editTitleEditing to true
	end try
end beginTitleEdit

on endTitleEdit()
	if editTitleField is missing value or editTitleLabel is missing value then return
	if not editTitleEditing then return
	try
		set t to trimWhitespace(editTitleField's stringValue() as text)
		if t is "" then set t to (editTitleLabel's stringValue() as text)
		editTitleLabel's setStringValue:t
		editTitleField's setHidden:true
		editTitleLabel's setHidden:false
		set editTitleEditing to false
	end try
end endTitleEdit

on beginDescEdit()
	if editDescTV is missing value or editDescLabel is missing value then return
	try
		endTitleEdit()
	end try
	try
		set t to (editDescLabel's stringValue() as text)
		if t is "No description" then set t to ""
		editDescTV's setString:t
		editDescLabel's setHidden:true
		if editDescScroll is not missing value then editDescScroll's setHidden:false
		editDescTV's |window|()'s makeFirstResponder:editDescTV
		set editDescEditing to true
	end try
end beginDescEdit

on endDescEdit()
	if editDescTV is missing value or editDescLabel is missing value then return
	if not editDescEditing then return
	try
		set t to textViewContents(editDescTV)
		set showT to t
		if showT is "" then set showT to "No description"
		editDescLabel's setStringValue:showT
		if editDescScroll is not missing value then editDescScroll's setHidden:true
		editDescLabel's setHidden:false
		set editDescEditing to false
	end try
end endDescEdit

-- Hide title/description editors as soon as focus leaves them
on controlTextDidEndEditing_(notification)
	try
		set obj to notification's |object|()
		if editTitleEditing and editTitleField is not missing value then
			if (obj is editTitleField) or (obj's isEqualTo:editTitleField) then endTitleEdit()
		end if
	end try
end controlTextDidEndEditing_

on textDidEndEditing_(notification)
	try
		set obj to notification's |object|()
		if editDescEditing and editDescTV is not missing value then
			if (obj is editDescTV) or (obj's isEqualTo:editDescTV) then endDescEdit()
		end if
	end try
end textDidEndEditing_

on addClickAndHover(viewRef, clickAction)
	-- Click to edit; pointing-hand cursor on hover
	try
		set gr to current application's NSClickGestureRecognizer's alloc()'s initWithTarget:me action:clickAction
		viewRef's addGestureRecognizer:gr
	end try
	try
		set opts to (current application's NSTrackingMouseEnteredAndExited as integer)
		set opts to opts + (current application's NSTrackingActiveAlways as integer)
		set opts to opts + (current application's NSTrackingInVisibleRect as integer)
		set ta to current application's NSTrackingArea's alloc()'s initWithRect:{0, 0, 0, 0} options:opts owner:me userInfo:(missing value)
		viewRef's addTrackingArea:ta
	end try
end addClickAndHover

on mouseEntered_(theEvent)
	try
		current application's NSCursor's pointingHandCursor()'s |push|()
	end try
end mouseEntered_

on mouseExited_(theEvent)
	try
		current application's NSCursor's |pop|()
	end try
end mouseExited_

on descAreaHeightForText(t, maxW)
	-- Dynamic height so description is fully readable (scroll only if very long)
	set raw to t as text
	if raw is "" or raw is "No description" then return 36
	set h to heightForWrappingText(raw, maxW, 12)
	if h < 36 then set h to 36
	if h > 280 then set h to 280
	return h
end descAreaHeightForText

on currentEditTitle()
	if editTitleEditing and editTitleField is not missing value then
		return trimWhitespace(editTitleField's stringValue() as text)
	end if
	if editTitleLabel is not missing value then
		return trimWhitespace(editTitleLabel's stringValue() as text)
	end if
	return ""
end currentEditTitle

on currentEditDescription()
	set t to ""
	if editDescEditing and editDescTV is not missing value then
		set t to textViewContents(editDescTV)
	else if editDescLabel is not missing value then
		set t to editDescLabel's stringValue() as text
	end if
	if t is "No description" then return ""
	return t
end currentEditDescription

-- Red traffic-light (×) must end the modal session (same as Cancel).
-- Without stopModal, runModalForWindow_ never returns and the droplet zombies.
on windowShouldClose_(sender)
	if currentModalKind is "editPack" then
		set editModalCode to 0
	else if currentModalKind is "templates" then
		set templatesModalCode to 0
	else
		set optionsModalCode to 0
		set optionsPanelRef to missing value
	end if
	current application's NSApp's stopModal()
	return true
end windowShouldClose_

-- Allow ⌘Q while the options panel is modal.
on applicationShouldTerminate_(sender)
	try
		current application's NSApp's stopModal()
	end try
	set optionsModalCode to 0
	return current application's NSTerminateNow
end applicationShouldTerminate_

on quitAnonymizerApp()
	-- Droplets can linger after AppKit modal; exit once open/run is done.
	try
		current application's NSApp's terminate_(missing value)
	on error
		try
			tell me to quit
		end try
	end try
end quitAnonymizerApp

on run
	-- Always open options; user adds files with + unless they drag-dropped (on open).
	try
		processFiles({})
	on error errMsg number errNum
		if errNum is -128 then
			quitAnonymizerApp()
			return
		end if
		display dialog "Anonymizer: " & errMsg buttons {"OK"} default button 1 with icon stop
	end try
	quitAnonymizerApp()
end run

on open theFiles
	try
		processFiles(normalizeFileList(theFiles))
	on error errMsg number errNum
		if errNum is -128 then
			quitAnonymizerApp()
			return
		end if
		display dialog "Anonymizer: " & errMsg buttons {"OK"} default button 1 with icon stop
	end try
	quitAnonymizerApp()
end open

on normalizeFileList(theFiles)
	try
		if class of theFiles is list then return theFiles
	end try
	return {theFiles}
end normalizeFileList

on filePOSIXPath(fRef)
	try
		return POSIX path of (fRef as alias)
	end try
	try
		return POSIX path of fRef
	end try
	try
		return fRef as text
	end try
	error "Could not read path for dropped file."
end filePOSIXPath

on isSupportedDocumentPath(pp)
	set low to do shell script "printf '%s' " & quoted form of pp & " | tr '[:upper:]' '[:lower:]'"
	if low ends with ".pdf" then return true
	if low ends with ".docx" then return true
	if low ends with ".txt" then return true
	if low ends with ".md" then return true
	if low ends with ".text" then return true
	if low ends with ".markdown" then return true
	return false
end isSupportedDocumentPath

on supportedTypesReadmeURL()
	return "https://github.com/arcane-tl/anonymizer#supported-file-types"
end supportedTypesReadmeURL

on unsupportedTypeMessage(pp)
	-- Keep in sync with anonymizer.util.files.unsupported_type_notice (body, no URL —
	-- Open guide… button opens the README so the link is actually clickable).
	set low to do shell script "printf '%s' " & quoted form of pp & " | tr '[:upper:]' '[:lower:]'"
	set bn to basenameFromPath(pp)
	set hint to ""
	set label to "(no extension)"
	if low ends with ".gdoc" then
		set label to ".gdoc"
		set hint to "That looks like a Google Docs shortcut (not the document itself)." & return & "In Google Docs: File → Download → Microsoft Word (.docx) or PDF Document."
	else if low ends with ".pages" then
		set label to ".pages"
		set hint to "That looks like a Mac Pages document." & return & "In Pages: File → Export To → Word or PDF."
	else if low ends with ".doc" then
		set label to ".doc"
		set hint to "Save or export as Word (.docx) or PDF first."
	else if low ends with ".odt" then
		set label to ".odt"
		set hint to "Save or export as Word (.docx) or PDF first."
	else if low ends with ".rtf" then
		set label to ".rtf"
		set hint to "Save or export as Word (.docx) or PDF first."
	else
		try
			set label to do shell script "bn=$(basename " & quoted form of low & "); case \"$bn\" in *.*) printf '.%s' \"${bn##*.}\" ;; *) printf '' ;; esac"
			if label is "" then set label to "(no extension)"
		end try
	end if
	set body to bn & "  ·  " & label
	if hint is not "" then set body to body & return & return & hint
	set body to body & return & return & "Convert it to PDF, Word (.docx), or plain text / Markdown, then try again."
	set body to body & return & return & "Supported extensions: .docx, .markdown, .md, .pdf, .text, .txt"
	return body
end unsupportedTypeMessage

on showUnsupportedTypeNotice(bodyText)
	-- NSAlert with Open guide… (opens README in browser — display dialog URLs aren't clickable).
	try
		set theAlert to current application's NSAlert's alloc()'s init()
		applyAlertChrome(theAlert)
		theAlert's setMessageText:"Unsupported file type"
		theAlert's setInformativeText:bodyText
		theAlert's addButtonWithTitle:"OK"
		theAlert's addButtonWithTitle:"Open guide…"
		set response to theAlert's runModal()
		-- Second button = Open guide…
		if response is (current application's NSAlertSecondButtonReturn) then
			open location supportedTypesReadmeURL()
		end if
		return
	end try
	-- Fallback if AppKit alert fails
	try
		set btn to button returned of (display dialog bodyText buttons {"Open guide…", "OK"} default button "OK" with icon note with title "Unsupported file type")
		if btn is "Open guide…" then open location supportedTypesReadmeURL()
	end try
end showUnsupportedTypeNotice

on pathListContains(lst, pp)
	repeat with itemPath in lst
		if (itemPath as text) is pp then return true
	end repeat
	return false
end pathListContains

on basenameFromPath(pp)
	try
		return do shell script "basename " & quoted form of pp
	end try
	return pp as text
end basenameFromPath

on basenamesFromPaths(paths)
	set names to {}
	repeat with pp in paths
		set end of names to basenameFromPath(pp as text)
	end repeat
	return names
end basenamesFromPaths

on processFiles(theFiles)
	-- Build mutable session path list (full POSIX paths)
	set optionsFilePaths to {}
	set optionsOutDir to ""
	set unsupportedNotice to ""
	set nIn to count of theFiles
	repeat with i from 1 to nIn
		set fRef to item i of theFiles
		set pp to filePOSIXPath(fRef)
		if pp ends with "/" then set pp to text 1 thru -2 of pp
		if isSupportedDocumentPath(pp) then
			if not pathListContains(optionsFilePaths, pp) then
				set end of optionsFilePaths to pp
			end if
		else if unsupportedNotice is "" then
			set unsupportedNotice to unsupportedTypeMessage(pp)
		end if
	end repeat
	if unsupportedNotice is not "" then
		showUnsupportedTypeNotice(unsupportedNotice)
	end if

	-- One window: files (+/−), mode, style, format, out folder, templates, review
	set choices to showOptionsPanel()
	if choices is missing value then return

	set modeArg to modeArg of choices
	set wantReview to wantReview of choices
	set wantFailNative to false
	try
		set wantFailNative to wantFailNative of choices
	end try
	set wantDebug to false
	try
		set wantDebug to wantDebug of choices
	end try
	set wantLetterhead to false
	try
		set wantLetterhead to wantLetterhead of choices
	end try
	set outputFormat to outputFormat of choices
	set redactStyle to redactStyle of choices
	set templateCSV to templateCSV of choices
	set outDirPath to outDirPath of choices
	set finalPaths to filePaths of choices
	set nFiles to count of finalPaths
	if nFiles is 0 then
		display dialog "Add at least one document." & return & return & "Use + under Files to choose PDF, DOCX, or text." buttons {"OK"} default button 1 with icon note with title "Anonymizer"
		return
	end if
	if modeArg is "extract" then
		set wantReview to false
		-- Extract: drop source from format list if present
		set fmtItems to splitByComma(outputFormat)
		set kept to {}
		repeat with itm in fmtItems
			set t to itm as text
			if t is not "source" and t is not "" then set end of kept to t
		end repeat
		if (count of kept) is 0 then set end of kept to "md"
		set outputFormat to joinWithDelimiter(kept, ",")
	end if

	set helper to resourcePath("run-anonymize.sh")
	set quotedPaths to {}
	repeat with pp in finalPaths
		set end of quotedPaths to quoted form of (pp as text)
	end repeat
	set fileArgs to my joinSpace(quotedPaths)

	set extraOpts to " --redact-style " & quoted form of redactStyle & " --format " & quoted form of outputFormat
	if templateCSV is not "" then set extraOpts to extraOpts & " --template " & quoted form of templateCSV
	if outDirPath is not "" then set extraOpts to extraOpts & " --out-dir " & quoted form of outDirPath
	-- Native-only gates when source is among selected formats
	set hasSource to false
	if outputFormat is "source" then set hasSource to true
	if outputFormat starts with "source," then set hasSource to true
	if outputFormat ends with ",source" then set hasSource to true
	if outputFormat contains ",source," then set hasSource to true
	if wantFailNative and hasSource then set extraOpts to extraOpts & " --fail-on-native-miss"
	if wantLetterhead and hasSource then set extraOpts to extraOpts & " --redact-letterhead-images"
	if wantDebug then set extraOpts to extraOpts & " --debug"

	-- Review and non-Review share one path: no Terminal.app.
	-- Review opens the Tk review window inside this do shell script call.
	if wantReview then
		display notification "Review window will open after analysis." with title "Anonymizer" subtitle "Review"
		set reviewFlag to " --review"
	else
		display notification "Working on " & (nFiles as text) & " file" & pluralS(nFiles) & "…" with title "Anonymizer"
		set reviewFlag to ""
	end if

	-- Never auto-open outputs. Summary window has per-file Open / Reveal.
	-- Commit the hide before the shell blocks the run loop (Review must be the only window).
	hideAnonymizerWindows()
	delay 0.2

	-- Quiet progress strip (separate process; this run loop stays blocked).
	set pathExport to "export PATH=\"$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH\"; "
	set progressPath to ""
	try
		set progressPath to do shell script "mktemp \"${TMPDIR:-/tmp}/anonymizer-progress.XXXXXX\""
		set progressJson to "{\"state\":\"running\",\"phase\":\"Starting\",\"index\":0,\"total\":" & (nFiles as text) & ",\"file\":\"\",\"fraction\":0}"
		do shell script "printf '%s\n' " & quoted form of progressJson & " > " & quoted form of progressPath
		do shell script pathExport & "nohup anonymize show-progress " & quoted form of progressPath & " >/dev/null 2>&1 &"
	end try

	set shellCmd to "export ANONYMIZER_OPEN=0; "
	if progressPath is not "" then set shellCmd to shellCmd & "export ANONYMIZER_PROGRESS_FILE=" & quoted form of progressPath & "; "
	set shellCmd to shellCmd & "bash " & quoted form of helper & reviewFlag & extraOpts & " " & modeArg & " " & fileArgs
	set exitCode to 0
	set shellOut to ""
	try
		set shellOut to do shell script shellCmd
	on error errMsg number errNum
		set exitCode to errNum
		set shellOut to errMsg
	end try

	if exitCode is not 0 then
		-- 130 / RESULT:cancelled: the user closed Review or cancelled save.
		-- Not an error, and nothing was written, so stay quiet (no stop-sign,
		-- no "files created" dialog). A mix of written files and cancels
		-- exits 0 from the helper and falls through to the summary below.
		if exitCode is 130 or (shellOut contains "RESULT:cancelled" and shellOut does not contain "error: anonymize failed") then
			return
		end if
		unhideAnonymizer()
		display dialog "Something went wrong:" & return & return & shellOut buttons {"OK"} default button 1 with icon stop with title "Anonymizer"
		return
	end if

	set outPaths to parseOutputLines(shellOut)
	set nOut to count of outPaths
	set summaryPath to parseSummaryLine(shellOut)

	display notification "Finished. Open results from the summary window." with title "Anonymizer" subtitle "Done"

	-- Detached polished Tk summary (survives droplet finishing).
	-- pathExport was set above for the progress strip.
	if summaryPath is not "" then
		try
			-- Background so do shell script returns immediately; --ephemeral deletes the temp JSON after load.
			do shell script pathExport & "nohup anonymize show-summary " & quoted form of summaryPath & " --ephemeral >/dev/null 2>&1 &"
		on error errMsg
			-- Fallback: blocking summary if detach fails
			try
				do shell script pathExport & "anonymize show-summary " & quoted form of summaryPath & " --ephemeral"
			on error
				unhideAnonymizer()
				display dialog "Done." & return & return & "Created:" & return & fileListSummary(basenameList(outPaths)) buttons {"OK"} default button 1 with title "Anonymizer"
				try
					do shell script "rm -f " & quoted form of summaryPath
				end try
			end try
		end try
		return
	end if

	-- No SUMMARY line (older CLI): simple Done dialog
	unhideAnonymizer()
	set resultBody to "Done" & return & return
	if nOut is 0 then
		set resultBody to resultBody & "Finished. Check next to your original files for Markdown and/or redacted source output."
	else
		set resultBody to resultBody & "Created:" & return & fileListSummary(basenameList(outPaths))
	end if

	try
		set doneBtn to button returned of (display dialog resultBody ¬
			buttons {"Show in Finder", "OK"} default button "OK" with title "Anonymizer")
	on error number errNum
		if errNum is -128 then return
		error
	end try
	if doneBtn is "Show in Finder" and nOut > 0 then
		try
			do shell script "open -R " & quoted form of (item 1 of outPaths)
		end try
	end if
end processFiles

-- Order every window out, then hide the app. Called before the long shell
-- so Review (a different process) is not covered by the options panel.
on hideAnonymizerWindows()
	try
		set wins to current application's NSApp's windows()
		repeat with w in wins
			try
				w's setLevel:0
				w's orderOut_(missing value)
			end try
		end repeat
	end try
	try
		current application's NSApp's hide_(missing value)
	end try
end hideAnonymizerWindows

on unhideAnonymizer()
	try
		current application's NSApp's unhide_(missing value)
		current application's NSApp's activateIgnoringOtherApps:true
	end try
end unhideAnonymizer

on templatesStatusLine(templateCSV)
	-- Ids only (wraps in UI); no count prefix / Templates… suffix
	if templateCSV is "" then return "No templates selected"
	set AppleScript's text item delimiters to ","
	set parts to text items of templateCSV
	set AppleScript's text item delimiters to ""
	set shown to ""
	repeat with p in parts
		if shown is not "" then set shown to shown & ", "
		set shown to shown & (p as text)
	end repeat
	return shown
end templatesStatusLine

on heightForWrappingText(titleText, maxW, fontSize)
	-- Measure multi-line height for fine-print status
	try
		set ns to current application's NSString's stringWithString:(titleText as text)
		set fnt to current application's NSFont's systemFontOfSize:fontSize
		set attrs to current application's NSDictionary's dictionaryWithObject:fnt forKey:(current application's NSFontAttributeName)
		set opts to (current application's NSStringDrawingUsesLineFragmentOrigin) as integer
		set rect to ns's boundingRectWithSize:{maxW, 1.0E+4} options:opts attributes:attrs
		set rList to rect as list
		set h to item 2 of item 2 of rList
		if h < 18 then set h to 18
		if h > 96 then set h to 96
		return (h as integer) + 4
	on error
		return 36
	end try
end heightForWrappingText

on makeWrappingFinePrint(titleText, x, y, w, h)
	set lab to current application's NSTextField's alloc()'s initWithFrame:{{x, y}, {w, h}}
	lab's setStringValue:titleText
	lab's setEditable:false
	lab's setBezeled:false
	lab's setBordered:false
	lab's setDrawsBackground:false
	lab's setFont:(current application's NSFont's systemFontOfSize:11)
	try
		lab's setTextColor:(current application's NSColor's tertiaryLabelColor())
	end try
	try
		lab's setAlignment:(current application's NSTextAlignmentLeft)
		lab's cell()'s setWraps:true
		lab's cell()'s setScrollable:false
		lab's setLineBreakMode:(current application's NSLineBreakByWordWrapping)
		lab's setMaximumNumberOfLines:0
	end try
	return lab
end makeWrappingFinePrint

on makeOutFolderPathLabel(titleText, x, y, w, h)
	-- Single-line muted path / default caption; height matches optical line for mid-align with Choose…
	set lab to current application's NSTextField's alloc()'s initWithFrame:{{x, y}, {w, h}}
	lab's setStringValue:titleText
	lab's setEditable:false
	lab's setSelectable:true
	lab's setBezeled:false
	lab's setBordered:false
	lab's setDrawsBackground:false
	lab's setFont:(current application's NSFont's systemFontOfSize:12)
	try
		lab's setTextColor:(current application's NSColor's secondaryLabelColor())
	end try
	try
		lab's setAlignment:(current application's NSTextAlignmentLeft)
		lab's cell()'s setWraps:false
		lab's cell()'s setScrollable:false
		lab's setLineBreakMode:(current application's NSLineBreakByTruncatingMiddle)
		lab's setMaximumNumberOfLines:1
		lab's setUsesSingleLineMode:true
	end try
	return lab
end makeOutFolderPathLabel

on loadEnabledTemplatesCSV()
	try
		set io to resourcePath("templates-io.sh")
		return do shell script "bash " & quoted form of io & " print-enabled"
	on error
		try
			set out to do shell script "export PATH=\"$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH\"; anonymize templates print-enabled 2>/dev/null"
			return out
		on error
			return "en-field-labels,en-legal-boilerplate,fi-field-labels,fi-legal-boilerplate"
		end try
	end try
end loadEnabledTemplatesCSV

on templatesIO(args)
	-- args is a shell fragment after the script path (already quoted pieces)
	set io to resourcePath("templates-io.sh")
	return do shell script "bash " & quoted form of io & " " & args
end templatesIO

on parseJSON(jsonStr)
	set s to current application's NSString's stringWithString:(jsonStr as text)
	set d to s's dataUsingEncoding:(current application's NSUTF8StringEncoding)
	set obj to current application's NSJSONSerialization's JSONObjectWithData:d options:0 |error|:(missing value)
	if obj is missing value then error "Could not parse templates JSON"
	return obj
end parseJSON

on textFromObj(obj)
	try
		if obj is missing value then return ""
		return obj as text
	on error
		return ""
	end try
end textFromObj

on packAtIndex(idx)
	if tmplPacks is missing value then return missing value
	set n to tmplPacks's |count|() as integer
	if idx < 0 or idx >= n then return missing value
	return tmplPacks's objectAtIndex:idx
end packAtIndex

on packIdAtIndex(idx)
	set p to packAtIndex(idx)
	if p is missing value then return ""
	return textFromObj(p's objectForKey:"id")
end packIdAtIndex

on joinLines(arr)
	set out to ""
	try
		set n to arr's |count|() as integer
		set i to 0
		repeat while i < n
			set oneLine to textFromObj(arr's objectAtIndex:i)
			if out is "" then
				set out to oneLine
			else
				set out to out & return & oneLine
			end if
			set i to i + 1
		end repeat
		return out
	on error
		set out to ""
		repeat with oneLine in arr
			if out is "" then
				set out to oneLine as text
			else
				set out to out & return & (oneLine as text)
			end if
		end repeat
		return out
	end try
end joinLines

on templatesReloadPacks()
	set raw to templatesIO("list")
	set tmplPacks to parseJSON(raw)
end templatesReloadPacks

on templatesCollectEnabledCSV()
	set csv to ""
	repeat with itemRef in tmplEnableBoxes
		set packId to packId of itemRef
		set btn to btn of itemRef
		set onState to false
		try
			if (btn's state() as integer) is 1 then set onState to true
			if (btn's state() as integer) is (current application's NSControlStateValueOn as integer) then set onState to true
		end try
		if onState then
			if csv is "" then
				set csv to packId
			else
				set csv to csv & "," & packId
			end if
		end if
	end repeat
	return csv
end templatesCollectEnabledCSV

on trimWhitespace(s)
	set t to s as text
	try
		set t to do shell script "printf %s " & quoted form of t & " | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'"
	end try
	return t
end trimWhitespace

on csvContainsId(csv, tid)
	set AppleScript's text item delimiters to ","
	set parts to text items of csv
	set AppleScript's text item delimiters to ""
	repeat with p in parts
		if (p as text) is tid then return true
	end repeat
	return false
end csvContainsId

on csvAddId(csv, tid)
	if tid is "" then return csv
	if csvContainsId(csv, tid) then return csv
	if csv is "" then return tid
	return csv & "," & tid
end csvAddId

on templatesCreateAndEdit()
	-- No name dialog: placeholder "New template", user renames in Edit
	try
		set newId to templatesIO("new")
		set newId to trimWhitespace(newId)
		set templatesExtraEnableId to newId
		showEditPackPanel(newId)
		set templatesModalCode to 3
		current application's NSApp's stopModal()
	on error errMsg
		display dialog "Could not create template:" & return & return & errMsg buttons {"OK"} default button 1 with icon stop with title "Anonymizer"
	end try
end templatesCreateAndEdit

on loadPackDict(packId)
	set raw to templatesIO("get " & quoted form of packId)
	return parseJSON(raw)
end loadPackDict

on editSaveCurrent()
	if editPackId is "" then return
	set p to missing value
	try
		set p to loadPackDict(editPackId)
	end try
	if p is missing value then return
	set isBuiltin to false
	try
		set isBuiltin to (p's objectForKey:"builtin") as boolean
	end try
	if isBuiltin then
		display dialog "Builtin templates are read-only. Use the copy icon in the list to duplicate one." buttons {"OK"} default button 1 with icon note with title "Anonymizer"
		return
	end if
	try
		endTitleEdit()
		endDescEdit()
	end try
	set titleText to currentEditTitle()
	if titleText is "" then
		display dialog "Name is required." buttons {"OK"} default button 1 with icon caution with title "Anonymizer"
		return
	end if
	set descText to currentEditDescription()
	set allowText to textViewContents(editAllowTV)
	set denyText to textViewContents(editDenyTV)
	set allowFile to do shell script "mktemp ${TMPDIR:-/tmp}/anonymizer-allow.XXXXXX"
	set denyFile to do shell script "mktemp ${TMPDIR:-/tmp}/anonymizer-deny.XXXXXX"
	set titleFile to do shell script "mktemp ${TMPDIR:-/tmp}/anonymizer-title.XXXXXX"
	set descFile to do shell script "mktemp ${TMPDIR:-/tmp}/anonymizer-desc.XXXXXX"
	try
		do shell script "printf %s " & quoted form of allowText & " > " & quoted form of allowFile
		do shell script "printf %s " & quoted form of denyText & " > " & quoted form of denyFile
		do shell script "printf %s " & quoted form of titleText & " > " & quoted form of titleFile
		do shell script "printf %s " & quoted form of descText & " > " & quoted form of descFile
		templatesIO("save " & quoted form of editPackId & " --allow-from " & quoted form of allowFile & " --deny-from " & quoted form of denyFile & " --title-from " & quoted form of titleFile & " --description-from " & quoted form of descFile)
		set editModalCode to 1
		current application's NSApp's stopModal()
	on error errMsg
		display dialog "Could not save template:" & return & return & errMsg buttons {"OK"} default button 1 with icon stop with title "Anonymizer"
	end try
	try
		do shell script "rm -f " & quoted form of allowFile & " " & quoted form of denyFile & " " & quoted form of titleFile & " " & quoted form of descFile
	end try
end editSaveCurrent

on makeInlineTitleLabel(initialText, x, y, w, h)
	set lab to current application's NSTextField's alloc()'s initWithFrame:{{x, y}, {w, h}}
	lab's setStringValue:initialText
	lab's setEditable:false
	lab's setSelectable:false
	lab's setBezeled:false
	lab's setBordered:false
	lab's setDrawsBackground:false
	lab's setFont:(current application's NSFont's boldSystemFontOfSize:15)
	try
		lab's setTextColor:(current application's NSColor's labelColor())
		lab's setLineBreakMode:(current application's NSLineBreakByTruncatingTail)
		lab's setToolTip:"Click to edit name"
	end try
	return lab
end makeInlineTitleLabel

on makeInlineDescLabel(initialText, x, y, w, h)
	set lab to current application's NSTextField's alloc()'s initWithFrame:{{x, y}, {w, h}}
	lab's setStringValue:initialText
	lab's setEditable:false
	lab's setSelectable:false
	lab's setBezeled:false
	lab's setBordered:false
	lab's setDrawsBackground:false
	lab's setFont:(current application's NSFont's systemFontOfSize:12)
	try
		lab's setTextColor:(current application's NSColor's secondaryLabelColor())
		lab's cell()'s setWraps:true
		lab's setLineBreakMode:(current application's NSLineBreakByWordWrapping)
		lab's setMaximumNumberOfLines:0
		lab's setToolTip:"Click to edit description"
	end try
	return lab
end makeInlineDescLabel

on makeInlineTitleField(initialText, x, y, w, h)
	set fillC to wellFillColor()
	set field to current application's NSTextField's alloc()'s initWithFrame:{{x, y}, {w, h}}
	field's setStringValue:initialText
	field's setEditable:true
	field's setSelectable:true
	field's setBezeled:false
	field's setBordered:false
	field's setDrawsBackground:true
	field's setFont:(current application's NSFont's boldSystemFontOfSize:15)
	field's setHidden:true
	field's setDelegate:me
	try
		field's setTextColor:(current application's NSColor's labelColor())
		field's setBackgroundColor:fillC
		field's setFocusRingType:(current application's NSFocusRingTypeNone)
	end try
	applyRoundedWell(field, 6)
	return field
end makeInlineTitleField

-- Focused edit panel. Click name/description to edit in place.
on showEditPackPanel(packId)
	set editPackId to packId
	set prevKind to currentModalKind
	set editTitleEditing to false
	set editDescEditing to false
	set p to missing value
	try
		set p to loadPackDict(editPackId)
	on error errMsg
		display dialog "Could not load template:" & return & return & errMsg buttons {"OK"} default button 1 with icon stop with title "Anonymizer"
		set currentModalKind to prevKind
		return
	end try
	if p is missing value then
		set currentModalKind to prevKind
		return
	end if

	set isBuiltin to false
	try
		set isBuiltin to (p's objectForKey:"builtin") as boolean
	end try
	set tmplTitle to textFromObj(p's objectForKey:"title")
	set tmplDesc to textFromObj(p's objectForKey:"description")
	set allowText to joinLines(p's objectForKey:"allow")
	set denyText to joinLines(p's objectForKey:"deny")

	set margin to 24
	set gapXs to 6
	set gapSm to 10
	set gapMd to 16
	set gapLg to 22
	set gapXl to 28
	set panelW to 500
	set iconSize to 44
	set titleRowH to iconSize
	set nameRowH to 26
	set fieldLabelH to 18
	set helpH to 16
	set boxH to 100
	set btnH to 32
	set btnW to 110
	set btnGap to 10
	set innerW to panelW - margin * 2
	set descShow to tmplDesc
	if descShow is "" then set descShow to "No description"
	set descRowH to descAreaHeightForText(descShow, innerW)

	set panelH to margin + titleRowH + gapSm + nameRowH + gapXs + descRowH + gapLg + fieldLabelH + gapXs + helpH + gapXs + boxH + gapMd + fieldLabelH + gapXs + helpH + gapXs + boxH + gapXl + btnH + margin

	set panelRect to current application's NSMakeRect(0, 0, panelW, panelH)
	set editPanel to (current application's NSPanel's alloc())
	set editPanel to (editPanel's initWithContentRect:panelRect styleMask:7 backing:2 defer:false)
	editPanel's setTitle:""
	editPanel's setLevel:9
	editPanel's setDelegate:me
	editPanel's setReleasedWhenClosed:false
	try
		editPanel's setPreventsApplicationTerminationWhenModal:false
	end try
	editPanel's |center|()

	set content to editPanel's contentView()

	set y to panelH - margin - titleRowH
	addTitleRowNamed(content, panelW, y, "Edit template")

	-- Name: bold label; user clicks to edit in place
	set y to y - gapSm - nameRowH
	set editTitleLabel to makeInlineTitleLabel(tmplTitle, margin, y, innerW, nameRowH)
	content's addSubview:editTitleLabel
	if isBuiltin then
		content's addSubview:(makeFinePrint("builtin", margin + innerW - 54, y + 4, 54, 16))
		set editTitleField to missing value
	else
		set editTitleField to makeInlineTitleField(tmplTitle, margin, y, innerW, nameRowH)
		content's addSubview:editTitleField
		addClickAndHover(editTitleLabel, "clickEditTitleLabel:")
	end if
	set editTitlePencil to missing value

	-- Description: full height for text; click to edit (user)
	set y to y - gapXs - descRowH
	set editDescLabel to makeInlineDescLabel(descShow, margin, y, innerW, descRowH)
	content's addSubview:editDescLabel
	if isBuiltin then
		set editDescTV to missing value
		set editDescScroll to missing value
	else
		set descPair to makeScrollText(tmplDesc, margin, y, innerW, descRowH)
		set editDescScroll to scroll of descPair
		set editDescTV to textView of descPair
		try
			editDescTV's setDelegate:me
		end try
		editDescScroll's setHidden:true
		content's addSubview:editDescScroll
		addClickAndHover(editDescLabel, "clickEditDescLabel:")
	end if
	set editDescPencil to missing value

	set y to y - gapLg - fieldLabelH
	content's addSubview:(makeLabel("Never redact (allow)", margin, y, innerW, fieldLabelH))
	set y to y - gapXs - helpH
	content's addSubview:(makeFinePrint("One word or phrase per line.", margin, y, innerW, helpH))
	set y to y - gapXs - boxH
	set allowPair to makeScrollText(allowText, margin, y, innerW, boxH)
	content's addSubview:(scroll of allowPair)
	set editAllowTV to textView of allowPair
	editAllowTV's setEditable:(not isBuiltin)

	set y to y - gapMd - fieldLabelH
	content's addSubview:(makeLabel("Always redact (deny)", margin, y, innerW, fieldLabelH))
	set y to y - gapXs - helpH
	content's addSubview:(makeFinePrint("One word or phrase per line.", margin, y, innerW, helpH))
	set y to y - gapXs - boxH
	set denyPair to makeScrollText(denyText, margin, y, innerW, boxH)
	content's addSubview:(scroll of denyPair)
	set editDenyTV to textView of denyPair
	editDenyTV's setEditable:(not isBuiltin)

	set y to margin
	if isBuiltin then
		set editCloseBtn to makeDialogButton("Close", margin + innerW - btnW, y, btnW, btnH, "clickEditClose:")
		content's addSubview:editCloseBtn
		try
			editCloseBtn's setKeyEquivalent:return
		end try
	else
		set saveX to margin + innerW - btnW
		set cancelX to saveX - btnGap - btnW
		set cancelBtn to makeDialogButton("Cancel", cancelX, y, btnW, btnH, "clickEditClose:")
		try
			cancelBtn's setKeyEquivalent:(ASCII character 27)
		end try
		set editSaveBtn to makeDialogButton("Save", saveX, y, btnW, btnH, "clickEditSave:")
		try
			editSaveBtn's setKeyEquivalent:return
		end try
		content's addSubview:cancelBtn
		content's addSubview:editSaveBtn
	end if

	set editModalCode to -1
	set currentModalKind to "editPack"
	current application's NSApp's activateIgnoringOtherApps:true
	editPanel's makeKeyAndOrderFront_(missing value)
	current application's NSApp's runModalForWindow_(editPanel)

	try
		editPanel's orderOut_(missing value)
		editPanel's setDelegate:(missing value)
		editPanel's |close|()
	end try
	set editAllowTV to missing value
	set editDenyTV to missing value
	set editTitleLabel to missing value
	set editTitleField to missing value
	set editTitlePencil to missing value
	set editDescLabel to missing value
	set editDescScroll to missing value
	set editDescTV to missing value
	set editDescPencil to missing value
	set editTitleEditing to false
	set editDescEditing to false
	set currentModalKind to prevKind
end showEditPackPanel

on capturePanelFrame(panelRef)
	-- NSRect as {{x, y}, {w, h}} list for rebuild restore
	try
		return panelRef's |frame|() as list
	on error
		return missing value
	end try
end capturePanelFrame

on placeTemplatesPanel(panelRef, panelW, panelH, savedFrame)
	-- First open: center. Rebuilds: keep top edge stable without jumping.
	-- IMPORTANT: setFrame uses *window* frame (includes title bar).
	-- panelW/panelH are *content* size — convert via frameRectForContentRect.
	if savedFrame is missing value then
		panelRef's |center|()
		return
	end if
	try
		set contentRect to current application's NSMakeRect(0, 0, panelW, panelH)
		set outerRect to panelRef's frameRectForContentRect:contentRect
		set outerList to outerRect as list
		set newW to item 1 of item 2 of outerList
		set newH to item 2 of item 2 of outerList
		set ox to item 1 of item 1 of savedFrame
		set oy to item 2 of item 1 of savedFrame
		set oldH to item 2 of item 2 of savedFrame
		-- Keep top edge fixed when height changes after add/delete
		set oy to oy + (oldH - newH)
		panelRef's setFrame:{{ox, oy}, {newW, newH}} display:true
	on error
		panelRef's |center|()
	end try
end placeTemplatesPanel

-- Enable-list panel only (options chrome). Edit opens a separate panel.
on showTemplatesPanel(enabledCSV)
	set workingCSV to enabledCSV
	set resultCSV to missing value
	set savedFrame to missing value

	repeat
		try
			templatesReloadPacks()
		on error errMsg
			display dialog "Could not load templates:" & return & return & errMsg & return & return & "Is the anonymize CLI installed?" buttons {"OK"} default button 1 with icon stop with title "Anonymizer"
			return missing value
		end try

		set nPacks to 0
		try
			set nPacks to tmplPacks's |count|() as integer
		end try
		if nPacks is 0 then
			display dialog "No templates found." buttons {"OK"} default button 1 with icon caution with title "Anonymizer"
			return missing value
		end if

		set margin to 24
		set gapXs to 6
		set gapSm to 10
		set gapLg to 22
		set panelW to 500
		set iconSize to 44
		set titleRowH to iconSize
		set subH to 40
		set rowH to 30
		set iconBtnW to 28
		set iconGap to 2
		-- pencil + duplicate + trash (trash only drawn for user)
		set iconsW to (iconBtnW * 3) + (iconGap * 2)
		set listH to (nPacks * rowH) + 16
		if listH > 280 then set listH to 280
		if listH < 120 then set listH to 120
		set btnH to 32
		set btnW to 110
		set midBtnW to 100
		set btnGap to 10

		-- No section title; one action row
		set panelH to margin + titleRowH + gapSm + subH + gapLg + listH + gapLg + btnH + margin

		set panelRect to current application's NSMakeRect(0, 0, panelW, panelH)
		set thePanel to (current application's NSPanel's alloc())
		set thePanel to (thePanel's initWithContentRect:panelRect styleMask:7 backing:2 defer:false)
		thePanel's setTitle:""
		thePanel's setLevel:8
		thePanel's setDelegate:me
		thePanel's setReleasedWhenClosed:false
		try
			thePanel's setPreventsApplicationTerminationWhenModal:false
		end try
		placeTemplatesPanel(thePanel, panelW, panelH, savedFrame)
		set tmplListPanel to thePanel

		set content to thePanel's contentView()
		set innerW to panelW - margin * 2
		set fillC to windowFillColor()

		set y to panelH - margin - titleRowH
		addTitleRowNamed(content, panelW, y, "Templates")

		set y to y - gapSm - subH
		content's addSubview:(makeCaption("Turn templates on for this run. Pencil edits lists; copy duplicates; trash deletes user templates.", margin, y, innerW, subH))

		set y to y - gapLg - listH

		set listScroll to current application's NSScrollView's alloc()'s initWithFrame:{{margin, y}, {innerW, listH}}
		listScroll's setHasVerticalScroller:true
		listScroll's setHasHorizontalScroller:false
		listScroll's setAutohidesScrollers:true
		applyRoundedScrollWell(listScroll)
		set docH to nPacks * rowH + 8
		if docH < listH then set docH to listH
		set listDoc to current application's NSView's alloc()'s initWithFrame:{{0, 0}, {innerW - 4, docH}}
		try
			listDoc's setWantsLayer:true
			listDoc's layer()'s setBackgroundColor:(fillC's CGColor())
		end try
		set tmplEnableBoxes to {}
		set i to 0
		repeat while i < nPacks
			set p to tmplPacks's objectAtIndex:i
			set pid to textFromObj(p's objectForKey:"id")
			set ttl to textFromObj(p's objectForKey:"title")
			set isBuiltin to false
			set kindLabel to "user"
			try
				if (p's objectForKey:"builtin") as boolean then
					set isBuiltin to true
					set kindLabel to "builtin"
				end if
			end try
			set rowY to docH - 4 - (i + 1) * rowH
			set cbW to innerW - 16 - iconsW - 10
			set cb to current application's NSButton's alloc()'s initWithFrame:{{8, rowY}, {cbW, rowH - 4}}
			cb's setButtonType:(current application's NSButtonTypeSwitch)
			cb's setTitle:(ttl & "  ·  " & kindLabel)
			cb's setFont:(current application's NSFont's systemFontOfSize:13)
			if csvContainsId(workingCSV, pid) then
				cb's setState:(current application's NSControlStateValueOn)
			else
				cb's setState:(current application's NSControlStateValueOff)
			end if
			listDoc's addSubview:cb
			set end of tmplEnableBoxes to {packId:pid, btn:cb}
			set ix to 8 + cbW + 4
			set iy to rowY + 1
			set ih to rowH - 6
			listDoc's addSubview:(makeIconButton(ix, iy, iconBtnW, ih, i, "pencil", "Edit template", "clickTemplatesEdit:"))
			set ix to ix + iconBtnW + iconGap
			listDoc's addSubview:(makeIconButton(ix, iy, iconBtnW, ih, i, "plus.square.on.square", "Duplicate template", "clickTemplatesDuplicate:"))
			set ix to ix + iconBtnW + iconGap
			if not isBuiltin then
				listDoc's addSubview:(makeIconButton(ix, iy, iconBtnW, ih, i, "trash", "Delete template", "clickTemplatesDelete:"))
			end if
			set i to i + 1
		end repeat
		listScroll's setDocumentView:listDoc
		content's addSubview:listScroll

		-- Action bar: + New left · Cancel + Done right (same logic as options)
		set y to margin
		set newBtn to makeDialogButton("+ New", margin, y, midBtnW, btnH, "clickTemplatesNew:")
		set doneX to margin + innerW - btnW
		set cancelX to doneX - btnGap - btnW
		set cancelBtn to makeDialogButton("Cancel", cancelX, y, btnW, btnH, "clickTemplatesCancel:")
		try
			cancelBtn's setKeyEquivalent:(ASCII character 27)
		end try
		set doneBtn to makeDialogButton("Done", doneX, y, btnW, btnH, "clickTemplatesDone:")
		doneBtn's setKeyEquivalent:return
		try
			doneBtn's setKeyEquivalentModifierMask:0
		end try
		content's addSubview:newBtn
		content's addSubview:cancelBtn
		content's addSubview:doneBtn

		set templatesModalCode to -1
		set currentModalKind to "templates"
		current application's NSApp's activateIgnoringOtherApps:true
		thePanel's makeKeyAndOrderFront_(missing value)
		current application's NSApp's runModalForWindow_(thePanel)
		set response to templatesModalCode

		-- Preserve toggles across rebuild; enable freshly duplicated templates
		try
			set workingCSV to templatesCollectEnabledCSV()
		end try
		if templatesExtraEnableId is not "" then
			set workingCSV to csvAddId(workingCSV, templatesExtraEnableId)
			set templatesExtraEnableId to ""
		end if

		-- Remember where the user put the window (rebuild must not re-center)
		set savedFrame to capturePanelFrame(thePanel)

		try
			thePanel's orderOut_(missing value)
			thePanel's setDelegate:(missing value)
			thePanel's |close|()
		end try
		set tmplListPanel to missing value
		set tmplEnableBoxes to {}

		if response is 1 then
			set resultCSV to workingCSV
			try
				templatesIO("set-enabled " & quoted form of resultCSV)
			on error errMsg
				display dialog "Could not save enabled templates:" & return & return & errMsg buttons {"OK"} default button 1 with icon caution with title "Anonymizer"
			end try
			exit repeat
		else if response is 3 then
			-- rebuild after edit/new/duplicate/delete — keep savedFrame
		else
			set resultCSV to missing value
			exit repeat
		end if
	end repeat

	set currentModalKind to "options"
	return resultCSV
end showTemplatesPanel

on openTemplatesUI(enabledCSV)
	return showTemplatesPanel(enabledCSV)
end openTemplatesUI

-- Section header: readable primary label (Mode, Output style, …)
on makeLabel(titleText, x, y, w, h)
	set lab to current application's NSTextField's alloc()'s initWithFrame:{{x, y}, {w, h}}
	lab's setStringValue:titleText
	lab's setEditable:false
	lab's setBezeled:false
	lab's setDrawsBackground:false
	lab's setFont:(current application's NSFont's boldSystemFontOfSize:13)
	try
		lab's setTextColor:(current application's NSColor's labelColor())
	end try
	return lab
end makeLabel

-- Supporting copy: secondary, slightly smaller
on makeCaption(titleText, x, y, w, h)
	set lab to current application's NSTextField's alloc()'s initWithFrame:{{x, y}, {w, h}}
	lab's setStringValue:titleText
	lab's setEditable:false
	lab's setBezeled:false
	lab's setDrawsBackground:false
	lab's setFont:(current application's NSFont's systemFontOfSize:12)
	try
		lab's setTextColor:(current application's NSColor's secondaryLabelColor())
	end try
	return lab
end makeCaption

-- Fine print under lists / file meta
on makeFinePrint(titleText, x, y, w, h)
	set lab to current application's NSTextField's alloc()'s initWithFrame:{{x, y}, {w, h}}
	lab's setStringValue:titleText
	lab's setEditable:false
	lab's setBezeled:false
	lab's setDrawsBackground:false
	lab's setFont:(current application's NSFont's systemFontOfSize:11)
	try
		lab's setTextColor:(current application's NSColor's tertiaryLabelColor())
	end try
	return lab
end makeFinePrint

-- Exclusive choice pop-up (pull-down list). selectedIndex is 0-based.
on makeOptionsPopup(titles, selectedIndex, x, y, w, h)
	set popup to current application's NSPopUpButton's alloc()'s initWithFrame:{{x, y}, {w, h}} pullsDown:false
	popup's removeAllItems()
	repeat with t in titles
		popup's addItemWithTitle:(t as text)
	end repeat
	set idx to selectedIndex as integer
	if idx < 0 then set idx to 0
	if idx > ((count of titles) - 1) then set idx to 0
	popup's selectItemAtIndex:idx
	try
		popup's setFont:(current application's NSFont's systemFontOfSize:13)
	end try
	return popup
end makeOptionsPopup

on wellFillColor()
	-- Editable text wells (allow/deny): slightly elevated control fill
	return current application's NSColor's controlBackgroundColor()
end wellFillColor

on windowFillColor()
	-- Files list + Templates list: blend with panel background
	return current application's NSColor's windowBackgroundColor()
end windowFillColor

on applyRoundedWell(viewRef, radius)
	-- Modern Mac rounded outline (no NSBezelBorder — bezel is square)
	try
		viewRef's setWantsLayer:true
		viewRef's layer()'s setCornerRadius:radius
		viewRef's layer()'s setMasksToBounds:true
		try
			viewRef's layer()'s setBorderWidth:0.5
			viewRef's layer()'s setBorderColor:(current application's NSColor's separatorColor()'s CGColor())
		end try
	end try
end applyRoundedWell

on makeScrollText(initialText, x, y, w, h)
	-- Rounded scroll well for allow/deny (control fill for contrast)
	set fillC to wellFillColor()
	set scroll to current application's NSScrollView's alloc()'s initWithFrame:{{x, y}, {w, h}}
	scroll's setHasVerticalScroller:true
	scroll's setHasHorizontalScroller:false
	scroll's setAutohidesScrollers:true
	scroll's setBorderType:(current application's NSNoBorder)
	try
		scroll's setDrawsBackground:true
		scroll's setBackgroundColor:fillC
	end try
	set tv to current application's NSTextView's alloc()'s initWithFrame:{{0, 0}, {w - 8, h - 8}}
	tv's setString:initialText
	tv's setFont:(current application's NSFont's systemFontOfSize:12)
	tv's setRichText:false
	tv's setImportsGraphics:false
	tv's setEditable:true
	tv's setSelectable:true
	tv's setVerticallyResizable:true
	tv's setHorizontallyResizable:false
	tv's setAutoresizingMask:(current application's NSViewWidthSizable)
	tv's textContainer()'s setContainerSize:{w - 20, 1.0E+7}
	tv's textContainer()'s setWidthTracksTextView:true
	try
		tv's setDrawsBackground:true
		tv's setBackgroundColor:fillC
		tv's setTextColor:(current application's NSColor's labelColor())
		tv's setInsertionPointColor:(current application's NSColor's labelColor())
	end try
	scroll's setDocumentView:tv
	applyRoundedWell(scroll, 8)
	return {scroll:scroll, textView:tv}
end makeScrollText

on applyRoundedScrollWell(scrollRef)
	-- Templates list: window-colored well + rounded outline
	set fillC to windowFillColor()
	try
		scrollRef's setBorderType:(current application's NSNoBorder)
		scrollRef's setDrawsBackground:true
		scrollRef's setBackgroundColor:fillC
	end try
	applyRoundedWell(scrollRef, 8)
end applyRoundedScrollWell

on filesListRowHeight()
	return 18
end filesListRowHeight

on filesListColumnCount(nFiles)
	if nFiles > 1 then return 2
	return 1
end filesListColumnCount

on filesListHeightForNames(names)
	-- Dynamic height: 1 column if single file, else 2 columns; empty well still visible
	set n to count of names
	if n < 1 then
		return filesListRowHeight() + 8
	end if
	set cols to filesListColumnCount(n)
	set rows to (n + cols - 1) div cols
	set rowH to filesListRowHeight()
	set h to rows * rowH + 4
	if h < rowH + 4 then set h to rowH + 4
	if h > 120 then set h to 120
	return h
end filesListHeightForNames

on makeFilesListWell(names, x, y, w, h)
	-- Window-colored, no border; 1–2 columns of file names
	set fillC to windowFillColor()
	set shell to current application's NSView's alloc()'s initWithFrame:{{x, y}, {w, h}}
	try
		shell's setWantsLayer:true
		shell's layer()'s setBackgroundColor:(fillC's CGColor())
		shell's layer()'s setBorderWidth:0
	end try
	set n to count of names
	if n < 1 then return shell
	set cols to filesListColumnCount(n)
	set rows to (n + cols - 1) div cols
	set rowH to filesListRowHeight()
	set colGap to 12
	set colW to (w - colGap * (cols - 1)) / cols
	set i to 0
	repeat while i < n
		set col to i mod cols
		set row to i div cols
		-- y from bottom of shell
		set ly to h - 2 - (row + 1) * rowH
		set lx to col * (colW + colGap)
		set nm to item (i + 1) of names as text
		set lab to current application's NSTextField's alloc()'s initWithFrame:{{lx, ly}, {colW, rowH}}
		lab's setStringValue:("• " & nm)
		lab's setEditable:false
		lab's setSelectable:true
		lab's setBezeled:false
		lab's setBordered:false
		lab's setDrawsBackground:false
		lab's setFont:(current application's NSFont's systemFontOfSize:12)
		try
			lab's setTextColor:(current application's NSColor's labelColor())
			lab's setBackgroundColor:(current application's NSColor's clearColor())
			lab's cell()'s setDrawsBackground:false
			lab's setLineBreakMode:(current application's NSLineBreakByTruncatingTail)
		end try
		shell's addSubview:lab
		set i to i + 1
	end repeat
	return shell
end makeFilesListWell

on truncateMiddle(s, maxLen)
	try
		set t to s as text
	on error
		return ""
	end try
	if (length of t) <= maxLen then return t
	if maxLen < 8 then return text 1 thru maxLen of t
	set keep to (maxLen - 1) div 2
	return (text 1 thru keep of t) & "…" & (text ((length of t) - keep + 1) thru -1 of t)
end truncateMiddle

on makeIconButton(x, y, w, h, tagIndex, symbolName, tooltipText, actionName)
	-- SF Symbol icon button (pencil / copy / trash / plus / minus)
	set btn to current application's NSButton's alloc()'s initWithFrame:{{x, y}, {w, h}}
	btn's setBezelStyle:(current application's NSBezelStyleInline)
	try
		btn's setBordered:false
	end try
	btn's setTarget:me
	btn's setAction:actionName
	btn's setTag:tagIndex
	set fallback to "•"
	if symbolName is "pencil" then set fallback to "✎"
	if symbolName is "trash" then set fallback to "⌫"
	if symbolName is "plus.square.on.square" then set fallback to "⧉"
	if symbolName is "plus" then set fallback to "+"
	if symbolName is "minus" then set fallback to "−"
	try
		set img to current application's NSImage's imageWithSystemSymbolName:symbolName accessibilityDescription:tooltipText
		if img is not missing value then
			btn's setImage:img
			btn's setImagePosition:(current application's NSImageOnly)
			try
				btn's setContentTintColor:(current application's NSColor's secondaryLabelColor())
			end try
		else
			btn's setTitle:fallback
			btn's setFont:(current application's NSFont's systemFontOfSize:13)
		end if
	on error
		btn's setTitle:fallback
		btn's setFont:(current application's NSFont's systemFontOfSize:13)
	end try
	try
		btn's setToolTip:tooltipText
	end try
	return btn
end makeIconButton

-- Read NSTextView contents. Must use |string|() — bare string() is an AppleScript keyword.
on textViewContents(tv)
	try
		set s to (tv's |string|()) as text
		return s
	on error
		try
			return (tv's stringValue() as text)
		on error
			return ""
		end try
	end try
end textViewContents

-- Main options panel: clear hierarchy, breathing room, HIG action bar
-- Uses session properties optionsFilePaths / optionsOutDir (mutable across rebuilds).
on updateCheckDisabled()
	try
		set raw to system attribute "ANONYMIZER_DISABLE_UPDATE_CHECK"
		if raw is missing value or raw is "" then return false
		set low to do shell script "printf '%s' " & quoted form of (raw as text) & " | tr '[:upper:]' '[:lower:]' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//'"
		return low is "1" or low is "true" or low is "yes" or low is "on"
	on error
		return false
	end try
end updateCheckDisabled

on pythonForUpdateCheck()
	try
		set cmd to "export PATH=\"$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH\"; bin=$(command -v anonymize) || exit 0; f=$bin; n=0; py=; while [ \"$n\" -lt 2 ] && [ -f \"$f\" ]; do line=$(head -n 1 \"$f\" | tr -d '\\r'); case \"$line\" in \\#!*python*) interp=${line#\\#!}; interp=${interp#\"${interp%%[![:space:]]*}\"}; case \"$interp\" in /usr/bin/env\\ *) py=$(command -v \"${interp#/usr/bin/env }\" || true);; *) py=$interp;; esac; break;; \\#!*bash*|\\#!*sh) target=$(sed -n 's/^exec \"\\([^\"]*\\)\".*/\\1/p; s/^exec \\([^ ]*\\).*/\\1/p' \"$f\" | head -n 1); [ -n \"$target\" ] || exit 0; target=${target//\\$INSTALL_ROOT/$HOME/.local/share/anonymizer}; f=$target; n=$((n + 1));; *) exit 0;; esac; done; [ -n \"$py\" ] && [ -x \"$py\" ] && printf '%s' \"$py\""
		return do shell script cmd
	on error
		return ""
	end try
end pythonForUpdateCheck

on loadUpdateNotice()
	-- The options panel is modal, so a background file-handle notification
	-- never arrives. Read the check before the panel is built.
	if optionsUpdateStarted then return
	set optionsUpdateStarted to true
	if updateCheckDisabled() then return
	set py to pythonForUpdateCheck()
	if py is "" then return
	set cmd to "export PATH=\"$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH\""
	try
		set ov to system attribute "ANONYMIZER_UPDATE_CHECK_OVERRIDE"
		if ov is not missing value and (ov as text) is not "" then
			set cmd to cmd & "; export ANONYMIZER_UPDATE_CHECK_OVERRIDE=" & quoted form of (ov as text)
		end if
	end try
	try
		set pp to system attribute "PYTHONPATH"
		if pp is not missing value and (pp as text) is not "" then
			set cmd to cmd & "; export PYTHONPATH=" & quoted form of (pp as text)
		end if
	end try
	set cmd to cmd & "; " & quoted form of py & " -m anonymizer.util.update_check"
	set raw to ""
	try
		set raw to do shell script cmd
	end try
	if raw is "" then return
	try
		set ns to current application's NSString's stringWithString:raw
		set rawData to ns's dataUsingEncoding:4
		applyUpdateCheckData(rawData)
	end try
end loadUpdateNotice

on applyUpdateCheckData(rawData)
	if rawData is missing value then return
	try
		if (rawData's |length|() as integer) is 0 then return
	end try
	set obj to missing value
	try
		set obj to current application's NSJSONSerialization's JSONObjectWithData:rawData options:0 |error|:(missing value)
	end try
	if obj is missing value then return
	set ver to ""
	set urlText to ""
	try
		set ver to (obj's objectForKey:"version") as text
		set urlText to (obj's objectForKey:"html_url") as text
	end try
	if ver is "" or urlText is "" then return
	if not releaseURLAllowed(urlText) then return
	set optionsUpdateVersion to ver
	set optionsUpdateURL to urlText
	if optionsPanelRef is missing value then return
	if optionsBannerApplied then return
	try
		insertUpdateBanner(optionsPanelRef)
	end try
end applyUpdateCheckData

on insertUpdateBanner(thePanel)
	if thePanel is missing value then return
	if optionsBannerApplied then return
	set optionsBannerApplied to true
	set content to thePanel's contentView()
	set oldH to optionsContentHeight
	set wide to optionsPanelWidth
	set bannerH to updateBannerIdleHeight()
	thePanel's setContentSize:(current application's NSMakeSize(wide, oldH + bannerH))
	addUpdateBanner(content, 0, oldH, wide, bannerH, optionsUpdateVersion)
	set optionsContentHeight to oldH + bannerH
	set optionsBannerApplied to true
end insertUpdateBanner

on updateBannerPad()
	return 2
end updateBannerPad

on updateBannerIdleHeight()
	-- One row: 32pt dialog button plus a short pad above and below.
	return 32 + updateBannerPad() + updateBannerPad()
end updateBannerIdleHeight

on updateBannerFillColor()
	-- A small step off the window color. Dark appearance lifts; light appearance settles.
	set base to current application's NSColor's windowBackgroundColor()
	set rgb to base's colorUsingColorSpace:(current application's NSColorSpace's sRGBColorSpace())
	set r to rgb's redComponent()
	set g to rgb's greenComponent()
	set b to rgb's blueComponent()
	set lift to 0.09
	if r > 0.5 then set lift to -0.06
	set r to r + lift
	set g to g + lift
	set b to b + lift
	if r < 0 then set r to 0
	if g < 0 then set g to 0
	if b < 0 then set b to 0
	if r > 1 then set r to 1
	if g > 1 then set g to 1
	if b > 1 then set b to 1
	return (current application's NSColor's colorWithCalibratedRed:r green:g blue:b alpha:1)
end updateBannerFillColor

on singleLineSize(titleText)
	set ns to current application's NSString's stringWithString:(titleText as text)
	set fnt to current application's NSFont's systemFontOfSize:13
	set attrs to current application's NSDictionary's dictionaryWithObject:fnt forKey:(current application's NSFontAttributeName)
	set sz to ns's sizeWithAttributes:attrs
	set rList to sz as list
	set lineW to (item 1 of rList) as integer
	set lineH to (item 2 of rList) as integer
	if lineH < 16 then set lineH to 16
	return {lineW + 2, lineH}
end singleLineSize

on placeUpdateBannerRow(buttonY)
	if optionsUpdateStrip is missing value then return
	if optionsUpdateStatusLabel is missing value then return
	if optionsUpdateVersionButton is missing value then return
	if optionsUpdateButton is missing value then return
	set stripW to optionsPanelWidth
	set btnW to 110
	set btnH to 32
	-- Cell inset, so the last glyph is not clipped.
	set sentenceSize to singleLineSize(optionsUpdateStatusLabel's stringValue() as text)
	set labelW to (item 1 of sentenceSize) + 12
	set labelH to item 2 of sentenceSize
	set totalW to labelW + 12 + btnW
	set originX to (stripW - totalW) div 2
	if originX < 12 then set originX to 12
	set labelY to buttonY + (btnH - labelH) div 2
	optionsUpdateStatusLabel's setFrame:(current application's NSMakeRect(originX, labelY, labelW, labelH))
	optionsUpdateButton's setFrame:(current application's NSMakeRect(originX + labelW + 12, buttonY, btnW, btnH))
end placeUpdateBannerRow

on addUpdateBanner(parentView, x, y, w, h, versionText)
	-- Layer CGColor does not bridge here. A custom NSBox does, and tracks appearance.
	-- It is a sibling behind the controls; an NSBox content view covers its own fill.
	set box to current application's NSBox's alloc()'s initWithFrame:(current application's NSMakeRect(x, y, w, h))
	box's setBoxType:4
	box's setBorderType:0
	box's setBorderWidth:0
	box's setTitlePosition:0
	box's setContentViewMargins:{0, 0}
	box's setFillColor:(updateBannerFillColor())
	parentView's addSubview:box
	set optionsUpdateFillBox to box
	set strip to current application's NSView's alloc()'s initWithFrame:(current application's NSMakeRect(x, y, w, h))
	set edge to current application's NSView's alloc()'s initWithFrame:(current application's NSMakeRect(0, 0, w, 1))
	edge's setWantsLayer:true
	try
		edge's layer()'s setBackgroundColor:((current application's NSColor's separatorColor())'s CGColor())
	end try
	strip's addSubview:edge

	set label to current application's NSTextField's alloc()'s initWithFrame:{{0, 0}, {10, 16}}
	label's setStringValue:("New version " & (versionText as text) & " available!")
	label's setEditable:false
	label's setBezeled:false
	label's setBordered:false
	label's setDrawsBackground:false
	label's setSelectable:false
	label's setFont:(current application's NSFont's systemFontOfSize:13)
	try
		label's setTextColor:(current application's NSColor's labelColor())
	end try
	strip's addSubview:label
	set optionsUpdateStatusLabel to label
	set optionsUpdateVersionButton to label
	set optionsUpdateSuffixLabel to missing value

	set updateBtn to makeDialogButton("Update", 0, 0, 110, 32, "clickUpdateApply:")
	try
		-- Same accent fill as Start, without taking the Return key.
		updateBtn's setBezelColor:(current application's NSColor's controlAccentColor())
	end try
	strip's addSubview:updateBtn
	set optionsUpdateButton to updateBtn

	parentView's addSubview:strip
	set optionsUpdateStrip to strip
	set optionsUpdateBannerY to y
	set optionsUpdateBannerHeight to h
	set optionsUpdateDetailLabel to missing value
	placeUpdateBannerRow(h - (32 + updateBannerPad()))
	return strip
end addUpdateBanner

on clickUpdateApply_(sender)
	if optionsUpdateBusy then return
	set optionsUpdateBusy to true
	try
		sender's setEnabled:false
		sender's setTitle:"Updating…"
	end try
	set py to pythonForUpdateCheck()
	if py is "" then
		showUpdateFailure("Update failed.")
		return
	end if
	set appPath to ""
	try
		set appPath to POSIX path of (path to me)
	end try
	if appPath ends with "/" then set appPath to text 1 thru -2 of appPath
	try
		set task to current application's NSTask's alloc()'s init()
		set pyURL to current application's NSURL's fileURLWithPath:py
		task's setExecutableURL:pyURL
		task's setArguments:{"-m", "anonymizer.util.update_apply", "mac", appPath, optionsUpdateURL, optionsUpdateVersion}
		set pipe to current application's NSPipe's pipe()
		task's setStandardOutput:pipe
		task's setStandardError:(current application's NSFileHandle's fileHandleWithNullDevice())
		set optionsUpdateTask to task
		set optionsUpdateReadHandle to pipe's fileHandleForReading()
		task's |launch|()
		-- Same modal run-loop limit as the availability check.
		set optionsUpdateTimer to current application's NSTimer's timerWithTimeInterval:0.4 target:me selector:"pollUpdateApply:" userInfo:(missing value) repeats:true
		current application's NSRunLoop's currentRunLoop()'s addTimer:optionsUpdateTimer forMode:(current application's NSRunLoopCommonModes)
	on error
		showUpdateFailure("Update failed.")
	end try
end clickUpdateApply_

on pollUpdateApply_(timer)
	set running to false
	try
		if optionsUpdateTask is not missing value then set running to ((optionsUpdateTask's isRunning()) as boolean)
	end try
	if running then return
	try
		timer's invalidate()
	end try
	set optionsUpdateTimer to missing value
	set rawData to missing value
	try
		set rawData to optionsUpdateReadHandle's readDataToEndOfFile()
	end try
	finishUpdateApply(rawData)
end pollUpdateApply_

on finishUpdateApply(rawData)
	set statusName to "fail"
	set detailText to "Update failed."
	set urlText to optionsUpdateURL
	if rawData is not missing value then
		try
			set obj to current application's NSJSONSerialization's JSONObjectWithData:rawData options:0 |error|:(missing value)
			if obj is not missing value then
				set statusName to (obj's objectForKey:"status") as text
				try
					set detailText to (obj's objectForKey:"detail") as text
				end try
				try
					set urlText to (obj's objectForKey:"html_url") as text
				end try
			end if
		end try
	end if
	if statusName is "ok" then
		try
			do shell script "open -a /Applications/Anonymizer.app"
		end try
		try
			tell me to quit
		end try
		return
	end if
	if statusName is "open-release" then
		set optionsUpdateURL to urlText
		clickUpdateLink_(me)
		showUpdateFailure("This copy was not installed with Homebrew. The release page is open.")
		return
	end if
	if urlText is not "" then set optionsUpdateURL to urlText
	showUpdateFailure(detailText)
end finishUpdateApply

on styleUpdateVersionAsLink()
	if optionsUpdateStatusLabel is missing value then return
	set prefix to "New version "
	set sentence to prefix & optionsUpdateVersion & " available!"
	try
		set mas to current application's NSMutableAttributedString's alloc()'s initWithString:sentence
		set fullRange to current application's NSMakeRange(0, (count of sentence))
		mas's addAttribute:(current application's NSFontAttributeName) value:(current application's NSFont's systemFontOfSize:13) range:fullRange
		mas's addAttribute:(current application's NSForegroundColorAttributeName) value:(current application's NSColor's labelColor()) range:fullRange
		set verRange to current application's NSMakeRange((count of prefix), (count of optionsUpdateVersion))
		mas's addAttribute:(current application's NSForegroundColorAttributeName) value:(current application's NSColor's linkColor()) range:verRange
		mas's addAttribute:(current application's NSUnderlineStyleAttributeName) value:(current application's NSNumber's numberWithInteger:1) range:verRange
		optionsUpdateStatusLabel's setAttributedStringValue:mas
	end try
	if optionsUpdateVersionLinked then return
	try
		set prefixSize to singleLineSize(prefix)
		set verSize to singleLineSize(optionsUpdateVersion)
		set labFrame to optionsUpdateStatusLabel's frame() as list
		set labX to (item 1 of item 1 of labFrame) as integer
		set labY to (item 2 of item 1 of labFrame) as integer
		set labH to (item 2 of item 2 of labFrame) as integer
		set hit to current application's NSButton's alloc()'s initWithFrame:{{labX + (item 1 of prefixSize), labY}, {(item 1 of verSize), labH}}
		hit's setTitle:""
		hit's setBordered:false
		hit's setTransparent:true
		hit's setTarget:me
		hit's setAction:"clickUpdateLink:"
		optionsUpdateStatusLabel's superview()'s addSubview:hit
		set optionsUpdateVersionLinked to true
	end try
end styleUpdateVersionAsLink

on growUpdateBanner(extra)
	if extra <= 0 then return
	if optionsPanelRef is missing value then return
	if optionsUpdateStrip is missing value then return
	set newContentH to optionsContentHeight + extra
	set newBannerH to optionsUpdateBannerHeight + extra
	optionsPanelRef's setContentSize:(current application's NSMakeSize(optionsPanelWidth, newContentH))
	optionsUpdateStrip's setFrame:(current application's NSMakeRect(0, optionsUpdateBannerY, optionsPanelWidth, newBannerH))
	if optionsUpdateFillBox is not missing value then
		optionsUpdateFillBox's setFrame:(current application's NSMakeRect(0, optionsUpdateBannerY, optionsPanelWidth, newBannerH))
	end if
	set optionsContentHeight to newContentH
	set optionsUpdateBannerHeight to newBannerH
end growUpdateBanner

on showUpdateFailure(messageText)
	set optionsUpdateBusy to false
	try
		if optionsUpdateButton is not missing value then
			optionsUpdateButton's setEnabled:true
			optionsUpdateButton's setTitle:"Update"
			optionsUpdateButton's setAction:"clickUpdateApply:"
		end if
	end try
	styleUpdateVersionAsLink()
	set msg to ""
	try
		set msg to messageText as text
	end try
	if msg is "" then
		placeUpdateBannerRow(optionsUpdateBannerHeight - (32 + updateBannerPad()))
		return
	end if
	set detailW to optionsPanelWidth - 48
	if detailW < 200 then set detailW to 200
	set measured to heightForWrappingText(msg, detailW, 11)
	set desired to updateBannerPad() + 32 + 4 + measured + 6
	set growBy to desired - optionsUpdateBannerHeight
	if growBy > 0 then growUpdateBanner(growBy)
	placeUpdateBannerRow(optionsUpdateBannerHeight - (32 + updateBannerPad()))
	if optionsUpdateDetailLabel is missing value then
		set detail to current application's NSTextField's alloc()'s initWithFrame:{{24, 2}, {detailW, measured}}
		detail's setEditable:false
		detail's setBezeled:false
		detail's setBordered:false
		detail's setDrawsBackground:false
		detail's setSelectable:true
		detail's setFont:(current application's NSFont's systemFontOfSize:11)
		try
			detail's setTextColor:(current application's NSColor's secondaryLabelColor())
			detail's setAlignment:(current application's NSTextAlignmentCenter)
			detail's cell()'s setWraps:true
			detail's cell()'s setScrollable:false
			detail's setLineBreakMode:(current application's NSLineBreakByWordWrapping)
		end try
		if optionsUpdateStrip is not missing value then optionsUpdateStrip's addSubview:detail
		set optionsUpdateDetailLabel to detail
	end if
	try
		optionsUpdateDetailLabel's setStringValue:msg
		optionsUpdateDetailLabel's setFrame:(current application's NSMakeRect(24, 2, detailW, measured))
	end try
end showUpdateFailure

on releaseURLAllowed(urlText)
	try
		if urlText is missing value or urlText is "" then return false
		set rawURL to urlText as text
		set u to current application's NSURL's |URLWithString|:rawURL
		if u is missing value then return false
		set schemeName to u's |scheme|()
		if schemeName is missing value then return false
		if (schemeName as text) is not "https" then return false
		set userName to u's |user|()
		if userName is not missing value then return false
		set userPass to u's |password|()
		if userPass is not missing value then return false
		set hostName to u's |host|()
		if hostName is missing value then return false
		set hostStr to hostName as text
		set hostLow to (current application's NSString's stringWithString:hostStr)'s lowercaseString() as text
		if hostLow is not "github.com" then return false
		set portVal to u's |port|()
		if portVal is not missing value then
			if (portVal as integer) is not 443 then return false
		end if
		set pathText to u's |path|()
		if pathText is missing value then return false
		set pathText to pathText as text
		if pathText does not start with "/arcane-tl/anonymizer/releases/" then return false
		if pathText contains "/../" or pathText ends with "/.." or pathText starts with "../" then return false
		return true
	on error
		return false
	end try
end releaseURLAllowed

on clickUpdateLink_(sender)
	if optionsUpdateURL is "" then return
	if not releaseURLAllowed(optionsUpdateURL) then return
	try
		set u to current application's NSURL's URLWithString:optionsUpdateURL
		if u is missing value then return
		current application's NSWorkspace's sharedWorkspace()'s openURL:u
	end try
end clickUpdateLink_

on showOptionsPanel()
	loadUpdateNotice()
	set templateCSV to loadEnabledTemplatesCSV()

	set lastModeRow to 0
	set lastStyleRow to 0
	-- optionsOutMd / Source / Pdf are script properties (persist across rebuilds)
	set lastReview to true
	set lastFailNative to false
	set lastLetterhead to false
	set lastDebug to false

	-- Design scale (comfortable, not sparse)
	set margin to 24
	set gapXs to 6 -- label → control
	set gapSm to 10 -- related controls
	set gapMd to 16 -- within a section cluster
	set gapLg to 22 -- between major sections
	set gapXl to 28 -- before action bar
	set panelW to 500
	set iconSize to 44
	set titleRowH to iconSize
	set subH to 18
	set filesLabelH to 18
	set modeLabelH to 18
	set styleLabelH to 18
	set formatLabelH to 18
	set outLabelH to 18
	set tmplLabelH to 18
	set popupH to 28 -- NSPopUpButton row height
	set checkH to 22
	set btnH to 32
	set btnW to 110
	set btnGap to 10
	set iconBtnW to 28
	set innerWForMeasure to panelW - margin * 2

	repeat
		set displayNames to basenamesFromPaths(optionsFilePaths)
		set nFiles to count of optionsFilePaths
		if nFiles is 0 then
			set header to "No documents yet"
		else
			set header to (nFiles as text) & " document" & pluralS(nFiles) & " ready"
		end if
		if optionsOutDir is "" then
			set saveCaption to "Saves next to original"
		else
			set saveCaption to "Saves to chosen folder"
		end if

		-- Status may change after Templates…; remeasure and grow/shrink panel
		set statusLineText to templatesStatusLine(templateCSV)
		set tmplStatusH to heightForWrappingText(statusLineText, panelW - margin * 2, 11)
		set filesH to filesListHeightForNames(displayNames)
		set outPathText to "same folder as source file (default)"
		if optionsOutDir is not "" then set outPathText to truncateMiddle(optionsOutDir, 48)
		-- Match Choose… / Clear button height so helper text can sit on the same midline
		set outPathH to btnH

		-- Main: Mode + Save as + folder + templates + Review + More options
		-- Expanded More options adds: style label/popup + fail + letterhead + debug
		set moreRowH to checkH
		set moreBlockH to 0
		if optionsMoreOpen then
			set moreBlockH to gapSm + styleLabelH + gapXs + popupH + gapSm + checkH + gapSm + checkH + gapSm + checkH
		end if
		-- With a banner, the strip replaces the 24pt top margin. Leave a short gap under it.
		set titleGap to margin
		if optionsUpdateVersion is not "" then set titleGap to updateBannerPad()
		set panelH to titleGap + titleRowH + gapSm + subH + gapLg + filesLabelH + gapXs + filesH + gapLg + modeLabelH + gapXs + popupH + gapLg + formatLabelH + gapXs + checkH + gapSm + checkH + gapSm + checkH + gapLg + outLabelH + gapXs + outPathH + gapLg + tmplLabelH + gapXs + tmplStatusH + gapMd + checkH + gapSm + moreRowH + moreBlockH + gapXl + btnH + margin
		set bannerH to updateBannerIdleHeight()
		if optionsUpdateVersion is not "" then set panelH to panelH + bannerH
		set panelRect to current application's NSMakeRect(0, 0, panelW, panelH)
		set thePanel to (current application's NSPanel's alloc())
		set thePanel to (thePanel's initWithContentRect:panelRect styleMask:7 backing:2 defer:false)
		thePanel's setTitle:""
		thePanel's setLevel:8
		thePanel's setDelegate:me
		thePanel's setReleasedWhenClosed:false
		try
			-- So ⌘Q is not blocked while runModalForWindow_ is active
			thePanel's setPreventsApplicationTerminationWhenModal:false
		end try
		thePanel's |center|()

		set optionsBannerApplied to false
		set optionsPanelRef to thePanel
		set optionsContentHeight to panelH
		set optionsPanelWidth to panelW

		set content to thePanel's contentView()
		set innerW to panelW - margin * 2

		-- Top-down cursor (AppKit Y grows upward; y is BOTTOM of each block)
		if optionsUpdateVersion is not "" then
			set y to panelH - bannerH
			try
				addUpdateBanner(content, 0, y, panelW, bannerH, optionsUpdateVersion)
				set optionsBannerApplied to true
			end try
			set y to y - titleGap - titleRowH
		else
			set y to panelH - titleGap - titleRowH
		end if
		addTitleRow(content, panelW, y)

		set y to y - gapSm - subH
		content's addSubview:(makeCaption(header & "  ·  " & saveCaption & "  ·  Private on this Mac", margin, y, innerW, subH))

		set y to y - gapLg - filesLabelH
		content's addSubview:(makeLabel("Files", margin, y, innerW - iconBtnW * 2 - 12, filesLabelH))
		-- + Add / − Remove (tooltips via makeIconButton)
		set addX to margin + innerW - iconBtnW
		set remX to addX - 6 - iconBtnW
		content's addSubview:(makeIconButton(remX, y - 4, iconBtnW, filesLabelH + 6, 0, "minus", "Remove file", "clickOptionsRemoveFiles:"))
		content's addSubview:(makeIconButton(addX, y - 4, iconBtnW, filesLabelH + 6, 0, "plus", "Add file", "clickOptionsAddFiles:"))

		set y to y - gapXs - filesH
		if nFiles is 0 then
			content's addSubview:(makeCaption("No files yet — use + to add", margin, y + filesH / 2 - 8, innerW, 16))
		else
			content's addSubview:(makeFilesListWell(displayNames, margin, y, innerW, filesH))
		end if

		set y to y - gapLg - modeLabelH
		content's addSubview:(makeLabel("Mode", margin, y, innerW, modeLabelH))

		set y to y - gapXs - popupH
		set modePopup to makeOptionsPopup(modeTitles, lastModeRow, margin, y, innerW, popupH)
		content's addSubview:modePopup

		set y to y - gapLg - formatLabelH
		content's addSubview:(makeLabel("Save as", margin, y, innerW, formatLabelH))

		-- Indent tick boxes under the section title
		set saveAsIndent to 16
		set saveAsX to margin + saveAsIndent
		set saveAsW to innerW - saveAsIndent

		set y to y - gapXs - checkH
		set outMdBox to current application's NSButton's alloc()'s initWithFrame:{{saveAsX, y}, {saveAsW, checkH}}
		outMdBox's setButtonType:(current application's NSButtonTypeSwitch)
		outMdBox's setTitle:"Markdown"
		if optionsOutMd then
			outMdBox's setState:(current application's NSControlStateValueOn)
		else
			outMdBox's setState:(current application's NSControlStateValueOff)
		end if
		outMdBox's setFont:(current application's NSFont's systemFontOfSize:13)
		content's addSubview:outMdBox

		set y to y - gapSm - checkH
		set outSourceBox to current application's NSButton's alloc()'s initWithFrame:{{saveAsX, y}, {saveAsW, checkH}}
		outSourceBox's setButtonType:(current application's NSButtonTypeSwitch)
		outSourceBox's setTitle:"Source filetype (PDF, DOCX, or MD)"
		if optionsOutSource then
			outSourceBox's setState:(current application's NSControlStateValueOn)
		else
			outSourceBox's setState:(current application's NSControlStateValueOff)
		end if
		outSourceBox's setFont:(current application's NSFont's systemFontOfSize:13)
		content's addSubview:outSourceBox

		set y to y - gapSm - checkH
		set outPdfBox to current application's NSButton's alloc()'s initWithFrame:{{saveAsX, y}, {saveAsW, checkH}}
		outPdfBox's setButtonType:(current application's NSButtonTypeSwitch)
		outPdfBox's setTitle:"PDF text"
		if optionsOutPdf then
			outPdfBox's setState:(current application's NSControlStateValueOn)
		else
			outPdfBox's setState:(current application's NSControlStateValueOff)
		end if
		outPdfBox's setFont:(current application's NSFont's systemFontOfSize:13)
		content's addSubview:outPdfBox

		set y to y - gapLg - outLabelH
		content's addSubview:(makeLabel("Output folder", margin, y, innerW, outLabelH))
		set y to y - gapXs - outPathH
		set pathW to innerW - 180
		if pathW < 160 then set pathW to 160
		-- Single-line helper optically centered to Choose… / Clear (same row y + btnH)
		set pathLineH to 16
		set pathTextY to y + ((btnH - pathLineH) div 2)
		content's addSubview:(makeOutFolderPathLabel(outPathText, margin, pathTextY, pathW, pathLineH))
		set chooseW to 90
		set clearW to 70
		set chooseX to margin + innerW - chooseW
		set clearX to chooseX - btnGap - clearW
		if optionsOutDir is not "" then
			set clearBtn to makeDialogButton("Clear", clearX, y, clearW, btnH, "clickOptionsClearOutDir:")
			content's addSubview:clearBtn
		end if
		set chooseBtn to makeDialogButton("Choose…", chooseX, y, chooseW, btnH, "clickOptionsChooseOutDir:")
		content's addSubview:chooseBtn

		set y to y - gapLg - tmplLabelH
		content's addSubview:(makeLabel("Active templates", margin, y, innerW, tmplLabelH))
		set y to y - gapXs - tmplStatusH
		set tmplStatusField to makeWrappingFinePrint(statusLineText, margin, y, innerW, tmplStatusH)
		content's addSubview:tmplStatusField

		set y to y - gapMd - checkH
		set reviewBox to current application's NSButton's alloc()'s initWithFrame:{{margin, y}, {innerW, checkH}}
		reviewBox's setButtonType:(current application's NSButtonTypeSwitch)
		reviewBox's setTitle:"Review findings before saving"
		if lastReview then
			reviewBox's setState:(current application's NSControlStateValueOn)
		else
			reviewBox's setState:(current application's NSControlStateValueOff)
		end if
		reviewBox's setFont:(current application's NSFont's systemFontOfSize:13)
		content's addSubview:reviewBox

		-- More options disclosure (style + native shareability)
		set y to y - gapSm - moreRowH
		set moreTitle to "▶  More options"
		if optionsMoreOpen then set moreTitle to "▼  More options"
		set moreBtn to makeDialogButton(moreTitle, margin, y - 2, 160, moreRowH + 4, "clickOptionsToggleMore:")
		try
			moreBtn's setBordered:false
		end try
		content's addSubview:moreBtn

		set stylePopup to missing value
		set failNativeBox to missing value
		set letterheadBox to missing value
		set debugBox to missing value
		if optionsMoreOpen then
			set moreIndent to 16
			set moreX to margin + moreIndent
			set moreW to innerW - moreIndent
			set y to y - gapSm - styleLabelH
			content's addSubview:(makeLabel("Output style", moreX, y, moreW, styleLabelH))
			set y to y - gapXs - popupH
			set stylePopup to makeOptionsPopup(styleTitles, lastStyleRow, moreX, y, moreW, popupH)
			content's addSubview:stylePopup

			set y to y - gapSm - checkH
			set failNativeBox to current application's NSButton's alloc()'s initWithFrame:{{moreX, y}, {moreW, checkH}}
			failNativeBox's setButtonType:(current application's NSButtonTypeSwitch)
			failNativeBox's setTitle:"Fail if native PDF/DOCX misses cleartext"
			if lastFailNative then
				failNativeBox's setState:(current application's NSControlStateValueOn)
			else
				failNativeBox's setState:(current application's NSControlStateValueOff)
			end if
			failNativeBox's setFont:(current application's NSFont's systemFontOfSize:13)
			content's addSubview:failNativeBox

			set y to y - gapSm - checkH
			set letterheadBox to current application's NSButton's alloc()'s initWithFrame:{{moreX, y}, {moreW, checkH}}
			letterheadBox's setButtonType:(current application's NSButtonTypeSwitch)
			letterheadBox's setTitle:"Black-box PDF letterhead/logo images"
			if lastLetterhead then
				letterheadBox's setState:(current application's NSControlStateValueOn)
			else
				letterheadBox's setState:(current application's NSControlStateValueOff)
			end if
			letterheadBox's setFont:(current application's NSFont's systemFontOfSize:13)
			content's addSubview:letterheadBox

			set y to y - gapSm - checkH
			set debugBox to current application's NSButton's alloc()'s initWithFrame:{{moreX, y}, {moreW, checkH}}
			debugBox's setButtonType:(current application's NSButtonTypeSwitch)
			debugBox's setTitle:"Debug provenance (source chips + run log)"
			if lastDebug then
				debugBox's setState:(current application's NSControlStateValueOn)
			else
				debugBox's setState:(current application's NSControlStateValueOff)
			end if
			debugBox's setFont:(current application's NSFont's systemFontOfSize:13)
			content's addSubview:debugBox
		end if

		-- Action bar: Templates… left · Cancel + Start right
		set y to margin
		set listsBtn to makeDialogButton("Templates…", margin, y, btnW, btnH, "clickOptionsLists:")
		set startX to margin + innerW - btnW
		set cancelX to startX - btnGap - btnW
		set cancelBtn to makeDialogButton("Cancel", cancelX, y, btnW, btnH, "clickOptionsCancel:")
		try
			cancelBtn's setKeyEquivalent:(ASCII character 27)
		end try
		set startBtn to makeDialogButton("Start", startX, y, btnW, btnH, "clickOptionsStart:")
		startBtn's setKeyEquivalent:return
		try
			-- Emphasize primary action (blue when focused)
			startBtn's setKeyEquivalentModifierMask:0
		end try
		content's addSubview:listsBtn
		content's addSubview:cancelBtn
		content's addSubview:startBtn

		set optionsModalCode to -1
		current application's NSApp's activateIgnoringOtherApps:true
		thePanel's makeKeyAndOrderFront_(missing value)
		current application's NSApp's runModalForWindow_(thePanel)
		set response to optionsModalCode

		set lastModeRow to modePopup's indexOfSelectedItem() as integer
		if lastModeRow < 0 then set lastModeRow to 0
		if lastModeRow > 2 then set lastModeRow to 0
		set lastReview to switchStateOn(reviewBox)
		set optionsOutMd to switchStateOn(outMdBox)
		set optionsOutSource to switchStateOn(outSourceBox)
		set optionsOutPdf to switchStateOn(outPdfBox)
		-- Style / fail / letterhead: read if this panel had them (before toggle flips optionsMoreOpen)
		try
			if stylePopup is not missing value then
				set lastStyleRow to stylePopup's indexOfSelectedItem() as integer
				if lastStyleRow < 0 then set lastStyleRow to 0
				if lastStyleRow > 1 then set lastStyleRow to 0
			end if
		end try
		try
			if failNativeBox is not missing value then set lastFailNative to switchStateOn(failNativeBox)
		end try
		try
			if letterheadBox is not missing value then set lastLetterhead to switchStateOn(letterheadBox)
		end try
		try
			if debugBox is not missing value then set lastDebug to switchStateOn(debugBox)
		end try

		-- Drop floating level so Tk Templates can stack above this panel.
		-- Keep panel ordered front (visible underneath) for Templates…;
		-- hide + close for Start/Cancel so no zombie level-8 panels linger.
		try
			thePanel's setLevel:0
		end try

		if response is 1 then
			try
				set optionsPanelRef to missing value
				thePanel's orderOut_(missing value)
				thePanel's setDelegate:(missing value)
				-- |close| escapes AppleScript reserved word "close"
				thePanel's |close|()
			end try
			set modeArg to item (lastModeRow + 1) of modeArgs
			set redactStyle to item (lastStyleRow + 1) of styleArgs
			-- Build --format from Save as ticks (already persisted above)
			set fmtParts to {}
			if optionsOutMd then set end of fmtParts to "md"
			if modeArg is not "extract" and optionsOutSource then set end of fmtParts to "source"
			if optionsOutPdf then set end of fmtParts to "pdf"
			if (count of fmtParts) is 0 then
				set end of fmtParts to "md"
				set optionsOutMd to true
			end if
			set outputFormat to joinWithDelimiter(fmtParts, ",")
			set wantReview to lastReview
			set wantFailNative to lastFailNative
			set wantLetterhead to lastLetterhead
			set wantDebug to lastDebug
			if modeArg is "extract" then
				set wantReview to false
			end if
			return {modeArg:modeArg, wantReview:wantReview, wantFailNative:wantFailNative, wantLetterhead:wantLetterhead, wantDebug:wantDebug, outputFormat:outputFormat, redactStyle:redactStyle, templateCSV:templateCSV, outDirPath:optionsOutDir, filePaths:optionsFilePaths}
		else if response is 4 then
			-- File list / out-dir changed — rebuild panel
			try
				set optionsPanelRef to missing value
				thePanel's orderOut_(missing value)
				thePanel's setDelegate:(missing value)
				thePanel's |close|()
			end try
		else if response is 2 then
			-- Templates… → shared Tk dialog; options stays visible under it
			try
				thePanel's orderFront_(missing value)
			end try
			set newCSV to openTemplatesUI(templateCSV)
			try
				set optionsPanelRef to missing value
				thePanel's orderOut_(missing value)
				thePanel's setDelegate:(missing value)
				thePanel's |close|()
			end try
			if newCSV is not missing value then
				set templateCSV to newCSV
			end if
			-- Next loop recreates panel at floating level 8 again
		else
			try
				set optionsPanelRef to missing value
				thePanel's orderOut_(missing value)
				thePanel's setDelegate:(missing value)
				thePanel's |close|()
			end try
			return missing value
		end if
	end repeat
end showOptionsPanel

on fileNamesForDisplay(names)
	-- Cap long lists; last row notes remaining count
	set maxShow to 20
	set out to {}
	set i to 0
	set n to count of names
	repeat with nm in names
		set i to i + 1
		if i > maxShow then
			set moreCount to n - maxShow
			set end of out to "… and " & (moreCount as text) & " more"
			exit repeat
		end if
		set end of out to (nm as text)
	end repeat
	return out
end fileNamesForDisplay

on fileListSummary(names)
	-- Used by result dialogs (single column text)
	set maxShow to 10
	set s to ""
	set i to 0
	repeat with nm in names
		set i to i + 1
		if i > maxShow then
			set moreCount to (count of names) - maxShow
			set s to s & "• … and " & (moreCount as text) & " more"
			return s
		end if
		set s to s & "• " & (nm as text) & return
	end repeat
	return s
end fileListSummary

on basenameList(paths)
	set names to {}
	repeat with p in paths
		set end of names to do shell script "basename " & quoted form of (p as text)
	end repeat
	return names
end basenameList

on pluralS(n)
	if n is 1 then return ""
	return "s"
end pluralS

on parseOutputLines(shellOut)
	set outPaths to {}
	set AppleScript's text item delimiters to return
	set linesList to text items of shellOut
	set AppleScript's text item delimiters to ""
	repeat with ln in linesList
		set s to ln as text
		if s starts with "OUTPUT:" then
			set p to text 8 thru -1 of s
			if length of p > 0 then set end of outPaths to p
		end if
	end repeat
	return outPaths
end parseOutputLines

on parseSummaryLine(shellOut)
	-- First SUMMARY:/abs/path.json from run-anonymize.sh stdout
	set AppleScript's text item delimiters to return
	set linesList to text items of shellOut
	set AppleScript's text item delimiters to ""
	repeat with ln in linesList
		set s to ln as text
		if s starts with "SUMMARY:" then
			set p to text 9 thru -1 of s
			if length of p > 0 then return p
		end if
	end repeat
	return ""
end parseSummaryLine

on resourcePath(resourceName)
	try
		return POSIX path of (path to resource resourceName)
	end try
	set appPosix to POSIX path of (path to me)
	if appPosix ends with ".app/" or appPosix ends with ".app" then
		set base to appPosix
		if base ends with "/" then set base to text 1 thru -2 of base
		return base & "/Contents/Resources/" & resourceName
	end if
	return (do shell script "dirname " & quoted form of appPosix) & "/" & resourceName
end resourcePath

on appVersion()
	-- Written at build time from pyproject.toml into Resources/VERSION
	try
		set v to do shell script "tr -d '[:space:]' < " & quoted form of resourcePath("VERSION")
		if v is not "" then return v
	end try
	return "dev"
end appVersion

on appTitle()
	return "Anonymizer (version " & appVersion() & ")"
end appTitle

on dialogIconImage()
	try
		set iconPath to resourcePath("Anonymizer-dialog.png")
		set img to current application's NSImage's alloc()'s initByReferencingFile:iconPath
		if img is missing value then return missing value
		return img
	on error
		return missing value
	end try
end dialogIconImage

-- Compact chrome for secondary NSAlert (Lists): squircle icon + title on system title line
on applyAlertChrome(alertRef)
	alertRef's setMessageText:appTitle()
	set img to dialogIconImage()
	if img is not missing value then alertRef's setIcon:img
end applyAlertChrome

-- Title strip: squircle + title text, vertically centered. yBottom = bottom of row.
on addTitleRowNamed(parentView, panelW, yBottom, titleText)
	set margin to 24
	set iconSize to 44
	set iconGap to 14
	set titleH to 22
	set rowH to iconSize
	set iconY to yBottom
	set titleY to yBottom + ((iconSize - titleH) / 2)

	set img to dialogIconImage()
	if img is not missing value then
		set iv to current application's NSImageView's alloc()'s initWithFrame:{{margin, iconY}, {iconSize, iconSize}}
		iv's setImage:img
		iv's setImageScaling:(current application's NSImageScaleProportionallyUpOrDown)
		iv's setEditable:false
		parentView's addSubview:iv
	end if

	set titleField to current application's NSTextField's alloc()'s initWithFrame:{{margin + iconSize + iconGap, titleY}, {panelW - margin * 2 - iconSize - iconGap, titleH}}
	titleField's setStringValue:titleText
	titleField's setEditable:false
	titleField's setBezeled:false
	titleField's setDrawsBackground:false
	titleField's setFont:(current application's NSFont's boldSystemFontOfSize:17)
	titleField's setSelectable:false
	try
		titleField's setTextColor:(current application's NSColor's labelColor())
	end try
	parentView's addSubview:titleField
	return rowH
end addTitleRowNamed

-- Title strip: squircle + version, vertically centered. yBottom = bottom of row.
on addTitleRow(parentView, panelW, yBottom)
	return addTitleRowNamed(parentView, panelW, yBottom, appTitle())
end addTitleRow

on makeDialogButton(titleText, x, y, w, h, actionName)
	set btn to current application's NSButton's alloc()'s initWithFrame:{{x, y}, {w, h}}
	btn's setTitle:titleText
	btn's setBezelStyle:(current application's NSBezelStyleRounded)
	btn's setControlSize:(current application's NSControlSizeRegular)
	btn's setFont:(current application's NSFont's systemFontOfSize:13)
	btn's setTarget:me
	btn's setAction:actionName
	return btn
end makeDialogButton

on joinSpace(lst)
	set AppleScript's text item delimiters to " "
	set s to lst as text
	set AppleScript's text item delimiters to ""
	return s
end joinSpace

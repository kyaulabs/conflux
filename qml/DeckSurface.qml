// SPDX-License-Identifier: AGPL-3.0-or-later
import QtQuick
import QtQuick.Controls
import QtQuick.Window
import "../brand/integration/qtquick" as Brand

Item {
    id: surface
    function tabOrder() {
        const items = [browseButton.tabTarget, loadButton.tabTarget, recoveryButton.tabTarget, deleteButton.tabTarget]
        for (let i = 0; i < hotCuePads.count; ++i)
            items.push(hotCuePads.itemAt(i).tabTarget)
        for (let i = 0; i < stemSliders.count; ++i)
            items.push(stemSliders.itemAt(i))
        return items.concat([loopInButton.tabTarget, loopOutButton.tabTarget, loopToggleButton.tabTarget,
                             vocalCue.tabTarget, cue.tabTarget, playButton.tabTarget, seek, jog, bpmReference,
                             tempo, masterTempoButton.tabTarget, resetButton.tabTarget])
    }
    readonly property bool atTrackEnd: Boolean(deck.loaded) && deck.durationSeconds > 0
        && deck.positionSeconds >= deck.durationSeconds && !deck.sourceReadError && !deck.buffering
        && !deck.cuePreview && !loop.active && !residentHold.active && !scratchState.active
        && (!tempoState.active || tempoState.finished)
    readonly property bool playIndicatorOn: controller.outputReady && Boolean(deck.playing) && !atTrackEnd
    readonly property string transportStatus: !deck.loaded ? "EMPTY" : deck.sourceReadError ? "READ ERROR"
                                             : !controller.outputReady ? "NO OUTPUT"
                                             : deck.buffering ? "BUFFERING" : deck.cuePreview ? "CUE PREVIEW"
                                             : atTrackEnd ? "END OF TRACK" : deck.playing ? "PLAYING" : "PAUSED"
    required property int deckIndex
    required property var controller
    readonly property var deck: controller.decks[deckIndex]
    readonly property bool showingPreparation: Boolean(deck.loading)
    readonly property var presentation: showingPreparation ? (deck.pendingPresentation || ({})) : deck
    readonly property real loadProgress: showingPreparation ? Math.max(0, Math.min(1, Number(deck.loadProgress) || 0)) : 1
    readonly property string sourceId: String(deck.sourceId || "")
    readonly property string sourceGeneration: String(deck.sourceGeneration || "0")
    readonly property bool canControl: Boolean(deck.loaded) && controller.outputReady && !deck.replacing
    readonly property var loop: deck.loop || ({})
    readonly property var hotCues: deck.hotCues || []
    property bool hotCueDeleteMode: false
    readonly property var tempoState: deck.tempo || ({})
    readonly property var scratchState: deck.scratch || ({})
    // A second touch can arrive before the next controller snapshot.
    readonly property bool scratchBusy: Boolean(scratchState.busy) || jogInput.scratchToken.length > 0
    readonly property string scratchHint: "Finish scratching before changing loops or tempo."
    readonly property bool liveStems: Boolean(deck.liveStems)
    readonly property var continuationState: deck.continuation || ({})
    readonly property var residentHold: deck.residentHold || ({})
    readonly property string residentIdentity: String(residentHold.outputSession || "0") + ":"
        + String(residentHold.rangeId || "0") + ":" + String(residentHold.sourceGeneration || "0")
    onResidentIdentityChanged: if (residentHoldDialog) residentHoldDialog.close()
    readonly property string recoveryDetail: String(residentHold.detail || "")
        + (residentHold.errorCode ? " Live stems reported an error." : "")
    readonly property var bpmState: deck.bpm || ({})
    readonly property var localTiming: deck.localTiming || ({})
    readonly property string localSourceKeyText: {
        const harmony = deck.harmony || ({})
        if (!deck.loaded || deck.replacing || showingPreparation)
            return ""
        if (harmony.status === "Ambiguous")
            return "SOURCE KEY AMBIGUOUS"
        if (harmony.status !== "Estimated" || !harmony.candidates || !harmony.candidates.length)
            return ""
        const key = harmony.candidates[0]
        const names = ["C", "C♯", "D", "E♭", "E", "F", "F♯", "G", "A♭", "A", "B♭", "B"]
        if (!Number.isInteger(key.tonic) || key.tonic < 0 || key.tonic >= names.length
                || (key.mode !== "Major" && key.mode !== "Minor"))
            return ""
        return "SOURCE KEY EST. " + names[key.tonic] + (key.mode === "Major" ? " MAJ" : " MIN")
    }
    readonly property real localBpm: Number(localTiming.bpm) || 0
    readonly property bool hasLocalTiming: Boolean(deck.loaded) && !showingPreparation
        && localTiming.status === "Estimated" && Number.isFinite(localBpm) && localBpm >= 20 && localBpm <= 400
    readonly property real referenceBpm: Number(bpmState.reference) || 0
    readonly property bool hasReferenceBpm: Boolean(deck.loaded) && Number.isFinite(referenceBpm) && referenceBpm >= 20 && referenceBpm <= 400
    readonly property real acknowledgedBpm: hasReferenceBpm ? referenceBpm * (1 + (Number(tempoState.percent) || 0) / 100) : 0
    readonly property bool canEditBpm: Boolean(deck.loaded) && !deck.replacing && !showingPreparation
    readonly property bool hasLoop: Boolean(loop.inSet) || Boolean(loop.outSet) || Boolean(loop.cached)
    readonly property bool canScratch: canControl && Boolean(scratchState.supported)
                                       && !liveStems && !deck.cueHeld && !deck.cuePreview
                                       && !deck.sourceReadError && !scratchState.errorCode
                                       && !hasLoop && !loop.active
    readonly property string scratchUnavailableReason: !deck.loaded ? "Load a prepared track first."
        : !canControl ? "Wait for audio output or track installation."
        : liveStems ? "Live stems do not support vinyl scratch."
        : deck.cueHeld || deck.cuePreview ? "Release CUE before scratching."
        : hasLoop || loop.active ? "Clear the stored manual loop first."
        : deck.sourceReadError || scratchState.errorCode ? "The prepared scratch source has a read error."
        : "Vinyl scratch is unavailable for this prepared source."
    readonly property bool canTempo: canControl && !scratchBusy && Boolean(tempoState.supported) && !deck.sourceReadError && !tempoState.errorCode
                                    && !deck.cuePreview && !residentHold.active
    readonly property bool canResetTempo: canControl && !scratchBusy && Boolean(tempoState.supported)
                                         && Boolean(tempoState.active) && !deck.cuePreview && !residentHold.active
    readonly property bool canLoop: canControl && !scratchBusy && Boolean(loop.supported) && !deck.sourceReadError
                                   && !deck.cuePreview && !tempoState.errorCode
    readonly property string deckName: deckIndex === 0 ? "Deck A" : "Deck B"
    readonly property color deckColor: deckIndex === 0 ? Brand.ConfluxTheme.deckA : Brand.ConfluxTheme.deckB
    readonly property color displayAccent: deckIndex === 0 ? "#58D6C3" : "#F2C568"
    readonly property string trackTitle: showingPreparation ? (presentation.title || deck.pendingName || "Preparing track…")
                                         : deck.loaded ? (deck.title || deck.name) : "Browse a local track"
    readonly property string artworkSource: (showingPreparation || deck.loaded) && typeof presentation.artworkDataUrl === "string"
                                             && presentation.artworkDataUrl.startsWith("data:image/png;base64,")
                                             ? presentation.artworkDataUrl : ""
    // Keep the design breakpoint independent of font-driven LCD growth.
    readonly property bool compactDisplay: designScreenHeight < 232
    // Keep enlarged credits on one line when the platter needs the vertical room.
    readonly property bool inlineCredits: compactDisplay && Brand.ConfluxTheme.textScale > 1.25
    readonly property real edge: width >= 560 ? 22 : 16
    readonly property real sideWidth: width >= 560 ? 76 : 66
    readonly property real designScreenHeight: Math.max(174, Math.min(height * 0.28,
        (width - 2 * edge - sideWidth - 14) * 0.60))
    readonly property real screenHeight: Math.max(designScreenHeight, waveform.y + waveform.height + 24)
    readonly property real hotCueTop: 40 + screenHeight + 20
    readonly property real loopTop: hotCueTop + 52
    readonly property real jogTop: loopTop + 60
    // Reserve a transport/tempo lane on either side of the circular platter.
    readonly property real jogDiameter: Math.max(220, Math.min(
        width - 2 * (edge + 56 + 8), height - jogTop - 30))
    property var cachedWaveform: []
    property var cachedWaveformIdentity: null
    signal browseRequested(int deck)
    implicitWidth: 470
    implicitHeight: 670

    function timeText(seconds) {
        const value = Math.max(0, Math.floor(Number(seconds) || 0))
        return Math.floor(value / 60) + ":" + String(value % 60).padStart(2, "0")
    }
    onCanEditBpmChanged: { if (!canEditBpm && bpmEditor) bpmEditor.close() }
    // A key held through a track change can repeat without a new physical press.
    property int repeatKey: 0
    function acceptStepKey(event) {
        event.accepted = true
        if (!event.isAutoRepeat)
            repeatKey = event.key
        return repeatKey === event.key
    }
    function releaseStepKey(event) {
        if (repeatKey !== event.key)
            return
        event.accepted = true
        if (!event.isAutoRepeat)
            repeatKey = 0
    }
    function stepHorizontal(slider, event) {
        if (event.key !== Qt.Key_Left && event.key !== Qt.Key_Right)
            return
        if (acceptStepKey(event)) {
            const increase = (event.key === Qt.Key_Right) !== slider.mirrored
            slider.requestStep(increase ? slider.stepSize : -slider.stepSize)
        }
    }
    Connections {
        target: surface.Window.window
        function onActiveFocusItemChanged() { surface.repeatKey = 0 }
    }
    onSourceIdChanged: {
        repeatKey = 0
        hotCueDeleteMode = false
        if (bpmEditor) bpmEditor.close()
        if (jogInput) jogInput.finishScratch()
        if (residentHoldDialog) residentHoldDialog.close()
    }
    onSourceGenerationChanged: {
        repeatKey = 0
        hotCueDeleteMode = false
        if (jogInput) jogInput.finishScratch()
    }
    onCanScratchChanged: { if (!canScratch && jogInput) jogInput.finishScratch() }
    onLoadProgressChanged: { if (waveform) waveform.requestPaint() }
    onShowingPreparationChanged: { if (waveform) waveform.requestPaint() }
    function refreshWaveform() {
        const current = controller.decks[deckIndex] || ({})
        // Accepted overviews are immutable until the controller replaces them.
        // Pending previews remain mutable and must invalidate the accepted key.
        const revision = current.waveformRevision
        const canCache = Boolean(current.loaded) && !current.loading
            && typeof revision === "string" && revision.length > 0
        const previous = cachedWaveformIdentity
        if (canCache && previous && previous.controller === controller
                && previous.deck === deckIndex && previous.revision === revision)
            return
        const identity = canCache ? ({controller: controller, deck: deckIndex, revision: revision}) : null
        if (!canCache)
            cachedWaveformIdentity = null
        const next = (current.loading ? current.pendingWaveform : current.waveform) || []
        let unchanged = next.length === cachedWaveform.length
        for (let index = 0; unchanged && index < next.length; ++index)
            unchanged = Number(next[index]) === Number(cachedWaveform[index])
        if (unchanged) {
            cachedWaveformIdentity = identity
            return
        }
        const copy = []
        for (let index = 0; index < next.length; ++index)
            copy.push(Number(next[index]))
        cachedWaveform = copy
        cachedWaveformIdentity = identity
        waveform.requestPaint()
    }
    function refreshTempo() {
        // Read one current controller snapshot rather than depending on the
        // reevaluation order of the deck/reference/range property bindings.
        const current = controller.decks[deckIndex] || ({})
        const bpm = current.bpm || ({})
        const state = current.tempo || ({})
        const reference = Number(bpm.reference)
        const known = Boolean(current.loaded) && Number.isFinite(reference) && reference >= 20 && reference <= 400
        const percent = Number(state.percent)
        const previousGuard = tempo.restoringAcknowledgement
        tempo.restoringAcknowledgement = true
        tempo.acknowledgedValue = known ? reference * (1 + (Number.isFinite(percent) ? percent : 0) / 100) : 0
        tempo.from = known ? 1.06 * reference : 1
        tempo.to = known ? .94 * reference : 0
        if (!tempo.pressed || tempo.discardDrag)
            tempo.value = tempo.acknowledgedValue
        tempo.restoringAcknowledgement = previousGuard
    }
    Component.onCompleted: { refreshWaveform(); refreshTempo(); seek.refreshAccepted() }
    Connections {
        target: surface.controller
        function onStateChanged() { surface.refreshWaveform(); surface.refreshTempo(); seek.refreshAccepted() }
    }
    Connections {
        target: Brand.ConfluxTheme
        function onDarkChanged() {
            waveform.requestPaint()
            knurl.requestPaint()
        }
    }

    Rectangle {
        anchors.fill: parent
        radius: 12
        border.width: 1
        border.color: Brand.ConfluxTheme.dark ? "#52585F" : "#92948F"
        gradient: Gradient {
            GradientStop { position: 0; color: Qt.lighter(Brand.ConfluxTheme.surface, 1.2) }
            GradientStop { position: 0.44; color: Brand.ConfluxTheme.surface }
            GradientStop { position: 1; color: Qt.darker(Brand.ConfluxTheme.surface, 1.18) }
        }
        Rectangle {
            x: 2
            y: parent.height - 12
            width: parent.width - 4
            height: 10
            radius: 3
            color: Brand.ConfluxTheme.dark ? "#0A0C0F" : "#B3B4AF"
        }
    }
    Repeater {
        model: 4
        Rectangle {
            required property int index
            x: index % 2 === 0 ? 9 : surface.width - 15
            y: index < 2 ? 10 : surface.height - 24
            width: 6
            height: 6
            radius: 3
            color: Brand.ConfluxTheme.dark ? "#0B0D10" : "#898E92"
            border.color: Brand.ConfluxTheme.dark ? "#555B63" : "#D3D5D2"
            Rectangle { anchors.centerIn: parent; width: 4; height: 1; color: Brand.ConfluxTheme.dark ? "#555B63" : "#454B50"; rotation: 28 }
        }
    }
    Label {
        objectName: "deck" + surface.deckIndex + "Ownership"
        x: surface.edge
        y: 13
        width: surface.width - 2 * surface.edge - 20
        height: Math.max(20, implicitHeight)
        text: surface.deckName.toUpperCase() + " / MANUAL"
        elide: Text.ElideRight
        Accessible.name: surface.deckName + " control ownership: Manual"
        font.family: Brand.ConfluxTheme.displayFont
        font.pixelSize: Brand.ConfluxTheme.textPixels(14)
        font.letterSpacing: 1.2
        color: Brand.ConfluxTheme.text
    }
    Rectangle {
        x: surface.width - surface.edge - 8
        y: 16
        width: 7
        height: 7
        radius: 3.5
        color: surface.deck.loaded ? surface.deckColor : Brand.ConfluxTheme.divider
    }

    Rectangle {
        id: display
        objectName: "deck" + surface.deckIndex + "Display"
        x: surface.edge
        y: 40
        width: surface.width - 2 * surface.edge - surface.sideWidth - 14
        height: surface.screenHeight
        radius: 5
        color: "#050A0B"
        border.color: Brand.ConfluxTheme.dark ? "#626B70" : "#848F92"
        border.width: 2
        Rectangle {
            anchors.fill: parent
            anchors.margins: 4
            color: "transparent"
            border.width: 1
            border.color: "#19272B"
        }
        Label {
            id: waveformKind
            x: 14
            y: 12
            objectName: "deck" + surface.deckIndex + "WaveformKind"
            Accessible.name: surface.deckName + ": " + text
            Accessible.description: surface.residentHold.configured ? surface.recoveryDetail : String(surface.continuationState.detail || "")
            HoverHandler { id: continuationHover }
            ToolTip {
                id: continuationTooltip
                visible: continuationHover.hovered && text.length > 0
                text: surface.residentHold.configured ? surface.recoveryDetail : String(surface.continuationState.detail || "")
                contentItem: Text {
                    objectName: "deck" + surface.deckIndex + "ContinuationTooltipText"
                    text: continuationTooltip.text
                    textFormat: Text.PlainText
                    font: continuationTooltip.font
                    color: continuationTooltip.palette.toolTipText
                    wrapMode: Text.Wrap
                    width: Math.min(implicitWidth, 420)
                }
            }
            text: surface.showingPreparation ? "PREPARING · " + (surface.deck.loadPhaseText || "Reading audio")
                  : !surface.deck.loaded ? "NO TRACK LOADED"
                  : surface.residentHold.configured ? String(surface.residentHold.text || "Recovery range selected").toUpperCase()
                  : surface.continuationState.text ? String(surface.continuationState.text).toUpperCase() + " · SOURCE WAVEFORM"
                  : surface.deck.overviewStem === "drums" ? "PREPARED STEMS · DRUMS WAVEFORM"
                  : surface.deck.overviewStem === "source" ? (surface.liveStems ? "LIVE STEMS" : "SAVED STEMS") + " · SOURCE WAVEFORM" : "LOCAL FILE"
            color: surface.displayAccent
            font.family: Brand.ConfluxTheme.monoFont
            font.pixelSize: Brand.ConfluxTheme.textPixels(10)
            font.letterSpacing: 0.5
            width: parent.width - 28
            elide: Text.ElideRight
            textFormat: Text.PlainText
        }
        Rectangle {
            id: artworkFrame
            objectName: "deck" + surface.deckIndex + "ArtworkFrame"
            x: 14
            y: Math.max(surface.compactDisplay ? 28 : 30, waveformKind.y + waveformKind.height + 4)
            width: surface.compactDisplay ? 48 : 64
            height: width
            radius: 3
            color: "#102024"
            border.color: "#304B50"
            Image {
                id: artwork
                objectName: "deck" + surface.deckIndex + "Artwork"
                anchors.fill: parent
                anchors.margins: 2
                source: surface.artworkSource
                fillMode: Image.PreserveAspectFit
                asynchronous: true
                cache: true
                opacity: surface.showingPreparation ? 0.4 + 0.6 * surface.loadProgress : 1
                visible: status === Image.Ready
                Accessible.role: Accessible.Graphic
                Accessible.name: surface.deckName + " artwork for " + surface.trackTitle
            }
            Item {
                objectName: "deck" + surface.deckIndex + "ArtworkPlaceholder"
                anchors.fill: parent
                visible: artwork.status !== Image.Ready
                Accessible.role: Accessible.Graphic
                Accessible.name: surface.deckName + " artwork unavailable"
                Rectangle {
                    anchors.horizontalCenter: parent.horizontalCenter
                    y: 6
                    width: parent.width * 0.52
                    height: width
                    radius: width / 2
                    color: "#081215"
                    border.color: "#3B5D62"
                    Rectangle {
                        anchors.centerIn: parent
                        width: parent.width * 0.38
                        height: width
                        radius: width / 2
                        color: surface.displayAccent
                        opacity: 0.65
                    }
                }
                Label {
                    anchors.horizontalCenter: parent.horizontalCenter
                    anchors.bottom: parent.bottom
                    anchors.bottomMargin: 4
                    text: surface.showingPreparation ? "LOADING" : surface.deck.loaded ? "NO ART" : "EMPTY"
                    textFormat: Text.PlainText
                    color: "#8EAAA7"
                    font.family: Brand.ConfluxTheme.monoFont
                    font.pixelSize: Brand.ConfluxTheme.textPixels(7)
                }
            }
        }
        Label {
            id: titleLabel
            objectName: "deck" + surface.deckIndex + "Title"
            x: artworkFrame.x + artworkFrame.width + 10
            y: artworkFrame.y
            width: parent.width - x - 14
            text: surface.trackTitle
            textFormat: Text.PlainText
            elide: Text.ElideRight
            maximumLineCount: 1
            color: surface.showingPreparation ? "#98AAA7" : "#EFF8F6"
            font.family: Brand.ConfluxTheme.displayFont
            font.pixelSize: Brand.ConfluxTheme.textPixels(surface.compactDisplay ? 18 : 26)
            Accessible.name: surface.deckName + " title: " + text
        }
        Label {
            id: trackArtist
            objectName: "deck" + surface.deckIndex + "Artist"
            x: titleLabel.x
            y: titleLabel.y + titleLabel.height + 1
            width: surface.inlineCredits ? (titleLabel.width - 10) / 2 : titleLabel.width
            text: surface.showingPreparation ? (surface.presentation.artist || "Reading track information…")
                  : surface.deck.loaded ? (surface.deck.artist || "Artist unknown") : "—"
            textFormat: Text.PlainText
            elide: Text.ElideRight
            maximumLineCount: 1
            color: "#B5CDC9"
            font.family: Brand.ConfluxTheme.bodyFont
            font.pixelSize: Brand.ConfluxTheme.textPixels(surface.compactDisplay ? 11 : 14)
            Accessible.name: surface.deckName + " artist: " + text
        }
        Label {
            id: trackAlbum
            objectName: "deck" + surface.deckIndex + "Album"
            x: surface.inlineCredits ? trackArtist.x + trackArtist.width + 10 : titleLabel.x
            y: surface.inlineCredits ? trackArtist.y : trackArtist.y + trackArtist.height + 1
            width: trackArtist.width
            text: surface.showingPreparation ? (surface.presentation.album || "")
                  : surface.deck.loaded ? (surface.deck.album || "Album unknown") : "—"
            textFormat: Text.PlainText
            elide: Text.ElideRight
            maximumLineCount: 1
            color: "#8EAAA7"
            font.family: Brand.ConfluxTheme.bodyFont
            font.pixelSize: Brand.ConfluxTheme.textPixels(surface.compactDisplay ? 10 : 12)
            Accessible.name: surface.deckName + " album: " + text
        }
        Label {
            id: elapsedLabel
            objectName: "deck" + surface.deckIndex + "Elapsed"
            x: 14
            y: Math.max(surface.compactDisplay ? 80 : 100,
                        artworkFrame.y + artworkFrame.height + 6, trackArtist.y + trackArtist.height + 6,
                        trackAlbum.y + trackAlbum.height + 6)
            width: Math.max(0, bpmReference.x - x - 8)
            text: surface.showingPreparation ? "—:—" : surface.deck.loaded ? surface.timeText(seek.pressed ? seek.value : surface.deck.positionSeconds) : "—:—"
            color: "#F2F8F4"
            font.family: Brand.ConfluxTheme.monoFont
            font.pixelSize: Brand.ConfluxTheme.textPixels(surface.compactDisplay ? 26 : 36)
        }
        Button {
            id: bpmReference
            objectName: "deck" + surface.deckIndex + "BpmReference"
            anchors.right: parent.right
            anchors.rightMargin: 14
            y: elapsedLabel.y
            width: Math.max(96, Math.max(bpmCurrent.implicitWidth, bpmStatus.implicitWidth, remainingLabel.implicitWidth)
                            + leftPadding + rightPadding)
            height: Math.max(44, bpmRows.implicitHeight + topPadding + bottomPadding)
            padding: 0
            enabled: surface.canEditBpm
            text: surface.showingPreparation ? "Preparing track; BPM not yet available"
                  : surface.hasReferenceBpm ? surface.acknowledgedBpm.toFixed(1) + " BPM · " + (surface.bpmState.manual ? "MANUAL" : "ESTIMATED")
                  : "BPM UNKNOWN · SET REFERENCE"
            Accessible.name: surface.deckName + " tempo, " + text + ", edit reference BPM"
            Accessible.description: "Edit the track's original-speed BPM. This changes the reference number, not the audio or deck sync."
            onClicked: bpmEditor.openForSource()
            background: Rectangle { color: "transparent"; border.color: parent.activeFocus ? surface.displayAccent : "transparent"; radius: 2 }
            contentItem: Column {
                id: bpmRows
                spacing: 0
                Label {
                    id: bpmCurrent
                    objectName: "deck" + surface.deckIndex + "BpmCurrent"
                    width: parent.width
                    height: Math.max(20, implicitHeight)
                    text: surface.showingPreparation ? "… BPM" : surface.hasReferenceBpm ? surface.acknowledgedBpm.toFixed(1) + " BPM" : "— BPM"
                    textFormat: Text.PlainText
                    color: surface.displayAccent
                    font.family: Brand.ConfluxTheme.monoFont
                    font.pixelSize: Brand.ConfluxTheme.textPixels(16)
                    horizontalAlignment: Text.AlignRight
                    verticalAlignment: Text.AlignVCenter
                }
                Label {
                    id: bpmStatus
                    objectName: "deck" + surface.deckIndex + "BpmStatus"
                    width: parent.width
                    height: Math.max(10, implicitHeight)
                    text: surface.showingPreparation ? "PREPARING" : surface.hasReferenceBpm ? (surface.bpmState.manual ? "MANUAL" : "ESTIMATED") : "SET REFERENCE"
                    color: "#8EAAA7"
                    font.family: Brand.ConfluxTheme.monoFont
                    font.pixelSize: Brand.ConfluxTheme.textPixels(8)
                    horizontalAlignment: Text.AlignRight
                    verticalAlignment: Text.AlignVCenter
                }
                Label {
                    id: remainingLabel
                    objectName: "deck" + surface.deckIndex + "Remaining"
                    width: parent.width
                    height: Math.max(14, implicitHeight)
                    text: !surface.showingPreparation && surface.deck.loaded ? "−" + surface.timeText(Math.max(0, surface.deck.durationSeconds - surface.deck.positionSeconds)) : "—:—"
                    color: surface.displayAccent
                    font.family: Brand.ConfluxTheme.monoFont
                    font.pixelSize: Brand.ConfluxTheme.textPixels(9)
                    horizontalAlignment: Text.AlignRight
                    verticalAlignment: Text.AlignVCenter
                }
            }
        }
        Label {
            id: localTempo
            // The compact LCD shares this row with the current file during a load.
            visible: !surface.compactDisplay || !trackStatus.visible
            objectName: "deck" + surface.deckIndex + "LocalTempo"
            x: 14
            y: Math.max(elapsedLabel.y + elapsedLabel.height, bpmReference.y + bpmReference.height) + 2
            width: parent.width - 28
            height: Math.max(12, implicitHeight)
            text: (surface.showingPreparation ? "LOCAL PREPARING"
                : surface.hasLocalTiming ? "LOCAL SOURCE EST. " + surface.localBpm.toFixed(1) + " BPM" : "LOCAL UNKNOWN")
                + (surface.localSourceKeyText ? "  ·  " + surface.localSourceKeyText : "")
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: "#8EAAA7"
            font.family: Brand.ConfluxTheme.monoFont
            font.pixelSize: Brand.ConfluxTheme.textPixels(8)
            horizontalAlignment: Text.AlignRight
            verticalAlignment: Text.AlignVCenter
            Accessible.name: surface.deckName + ", " + text
            Accessible.description: (surface.hasLocalTiming
                ? "Original-speed interbeat estimate from "
                    + (Number(surface.localTiming.firstFrame) / 48000).toFixed(3) + " to "
                    + (Number(surface.localTiming.endFrame) / 48000).toFixed(3)
                    + " source seconds. Confidence is unknown. Reference BPM and playback are unchanged."
                : "Local tempo is unknown. Reference BPM and playback are unchanged.")
                + (surface.localSourceKeyText ? " Source key analysis uses the original recording before tempo or pitch processing. Local key confidence is unknown." : "")
        }
        Label {
            id: trackStatus
            objectName: "deck" + surface.deckIndex + "TransportStatus"
            x: 14
            y: surface.compactDisplay ? localTempo.y : Math.max(148, localTempo.y + localTempo.height + 6)
            visible: !surface.compactDisplay || (surface.showingPreparation && surface.deck.loaded)
            Accessible.name: surface.deckName + ", " + text
            text: surface.deck.replacing ? "SWITCHING TRACK"
                  : surface.showingPreparation ? (surface.deck.loaded ? "CURRENT AUDIO: " + surface.deck.name : "WAITING FOR PREPARED AUDIO")
                  : surface.deck.loaded ? surface.transportStatus + "  ·  STEREO 48 kHz" : "LOAD TO PREPARE AUDIO"
            textFormat: Text.PlainText
            width: parent.width - 28
            elide: Text.ElideRight
            color: "#8EAAA7"
            font.family: Brand.ConfluxTheme.monoFont
            font.pixelSize: Brand.ConfluxTheme.textPixels(surface.compactDisplay ? 8 : 9)
            maximumLineCount: 1
        }
        Canvas {
            id: waveform
            objectName: "deck" + surface.deckIndex + "Waveform"
            x: 14
            y: Math.max(surface.designScreenHeight - height - 24,
                        (surface.compactDisplay ? localTempo.y + localTempo.height
                         : trackStatus.y + trackStatus.height) + 8)
            width: parent.width - 28
            height: surface.compactDisplay ? 31 : 47 + Math.max(0, surface.designScreenHeight - 250)
            onWidthChanged: requestPaint()
            onHeightChanged: requestPaint()
            onPaint: {
                const ctx = getContext("2d")
                ctx.reset()
                ctx.strokeStyle = "#304545"
                ctx.lineWidth = 1
                ctx.beginPath()
                ctx.moveTo(0, height / 2)
                ctx.lineTo(width, height / 2)
                ctx.stroke()
                const values = surface.cachedWaveform
                if (!values.length)
                    return
                const step = width / values.length
                for (let index = 0; index < values.length; ++index) {
                    const peak = Math.max(0, Math.min(1, Number(values[index]) || 0))
                    const bar = peak * (height - 6)
                    ctx.fillStyle = surface.showingPreparation && index / values.length >= surface.loadProgress
                                    ? "#52605E" : surface.displayAccent
                    if (bar > 0)
                        ctx.fillRect(index * step, (height - bar) / 2, Math.max(1, step * 0.72), bar)
                }
            }
        }
        Slider {
            id: seek
            objectName: "deck" + surface.deckIndex + "Seek"
            x: 10
            y: waveform.y - 4
            width: parent.width - 20
            height: waveform.height + (surface.compactDisplay ? 13 : 8)
            leftPadding: 4
            rightPadding: 4
            from: 0
            to: 0.001
            // Qt 6.4's accessibility bridge reads these range properties.
            readonly property real minimumValue: Math.min(from, to)
            readonly property real maximumValue: Math.max(from, to)
            stepSize: 0.1
            enabled: surface.canControl
            visible: !surface.showingPreparation
            pressed: seekInput.gestureActive && (seekInput.pressed || seekInput.touchId >= 0)
            readonly property var hostWindow: Window.window
            Accessible.name: surface.deckName + " overview position"
            Accessible.description: "Seek within the loaded track. Overview peaks are normalized to that source."
            function accessibleIncreaseAction() { requestStep(stepSize) }
            function accessibleDecreaseAction() { requestStep(-stepSize) }
            function requestStep(seconds) {
                if (enabled && visible && !seekInput.gestureActive)
                    surface.controller.jogFrames(surface.deckIndex, Math.round(seconds * 48000))
            }
            Keys.onPressed: event => surface.stepHorizontal(seek, event)
            Keys.onReleased: event => surface.releaseStepKey(event)
            property bool inputReady: false
            property bool restoringAcknowledgement: false
            property real acknowledgedValue: 0
            function refreshAccepted() {
                const current = surface.controller.decks[surface.deckIndex] || ({})
                const duration = Number(current.durationSeconds)
                const position = Number(current.positionSeconds)
                const previousGuard = restoringAcknowledgement
                restoringAcknowledgement = true
                // Keep range clamps and source replacement in the same guarded
                // snapshot; neither is an input request.
                to = Number.isFinite(duration) && duration > 0 ? duration : 0.001
                acknowledgedValue = Number.isFinite(position) ? Math.max(0, Math.min(to, position)) : 0
                if (!seekInput.gestureActive)
                    value = acknowledgedValue
                restoringAcknowledgement = previousGuard
            }
            onValueChanged: {
                if (!inputReady || restoringAcknowledgement)
                    return
                if (seekInput.gestureActive) {
                    // An accessible value write must not replace the held preview.
                    if (value !== seekInput.previewValue)
                        value = seekInput.previewValue
                    return
                }
                const candidate = value
                restoringAcknowledgement = true
                if (enabled && visible && Number.isFinite(candidate)
                    && Math.abs(candidate - acknowledgedValue) > 1e-9)
                    surface.controller.seekSeconds(surface.deckIndex, candidate)
                refreshAccepted()
                restoringAcknowledgement = false
            }
            onActiveFocusChanged: { if (!activeFocus && seekInput && seekInput.touchId < 0) seekInput.cancelGesture() }
            onHostWindowChanged: { if ((!hostWindow || !hostWindow.active) && seekInput) seekInput.cancelGesture() }
            Connections {
                target: seek.hostWindow
                function onActiveChanged() { if (!seek.hostWindow.active) seekInput.cancelGesture() }
                function onVisibleChanged() { if (!seek.hostWindow.visible) seekInput.cancelGesture() }
            }
            Component.onCompleted: { inputReady = true; refreshAccepted() }
            MouseArea {
                id: seekInput
                objectName: "deck" + surface.deckIndex + "SeekInput"
                anchors.fill: parent
                z: 1
                enabled: seek.enabled
                acceptedButtons: Qt.LeftButton
                preventStealing: true
                Accessible.ignored: true
                property bool gestureActive: false
                property real previewValue: 0
                property int touchId: -1
                property string gestureSource: ""
                property string gestureGeneration: ""
                onGestureActiveChanged: { if (!gestureActive) seek.refreshAccepted() }
                function valueAtPointer(pointerX) {
                    const span = Math.max(1, seek.availableWidth - seek.handle.width)
                    let position = Math.max(0, Math.min(1,
                        (pointerX - seek.leftPadding - seek.handle.width / 2) / span))
                    if (seek.mirrored)
                        position = 1 - position
                    return Math.max(seek.from, Math.min(seek.to, seek.valueAt(position)))
                }
                function updatePreview(pointerX) {
                    previewValue = valueAtPointer(pointerX)
                    seek.value = previewValue
                }
                function beginGesture(pointerX, contactId) {
                    if (gestureActive)
                        return
                    seek.forceActiveFocus(Qt.MouseFocusReason)
                    gestureSource = surface.sourceId
                    gestureGeneration = surface.sourceGeneration
                    touchId = contactId
                    gestureActive = true
                    updatePreview(pointerX)
                }
                function cancelGesture() {
                    gestureActive = false
                    touchId = -1
                }
                function releaseGesture(pointerX) {
                    const seconds = valueAtPointer(pointerX)
                    const commit = gestureActive && surface.canControl
                        && gestureSource === surface.sourceId && gestureGeneration === surface.sourceGeneration
                    cancelGesture()
                    if (commit)
                        surface.controller.seekSeconds(surface.deckIndex, seconds)
                }
                onPressed: mouse => beginGesture(mouse.x, -1)
                onPositionChanged: mouse => {
                    if (pressed && gestureActive && touchId < 0)
                        updatePreview(mouse.x)
                }
                onReleased: mouse => { if (touchId < 0) releaseGesture(mouse.x) }
                onCanceled: { if (touchId < 0) cancelGesture() }
                onEnabledChanged: { if (!enabled) cancelGesture() }
                onVisibleChanged: { if (!visible) cancelGesture() }
                Connections {
                    target: surface
                    function onSourceIdChanged() { seekInput.cancelGesture() }
                    function onSourceGenerationChanged() { seekInput.cancelGesture() }
                }
            }
            MultiPointTouchArea {
                objectName: "deck" + surface.deckIndex + "SeekTouch"
                anchors.fill: parent
                z: 2
                enabled: seek.enabled
                // Qt delivers the accepted touch to this area until release.
                // Taking a whole-gesture grab can interrupt the peer waveform.
                mouseEnabled: false
                Accessible.ignored: true
                onPressed: points => seekInput.beginGesture(points[0].x, points[0].pointId)
                function heldTouch(points) {
                    for (const point of points) {
                        if (point.pointId === seekInput.touchId)
                            return point
                    }
                    return null
                }
                onUpdated: points => {
                    const point = heldTouch(points)
                    if (point)
                        seekInput.updatePreview(point.x)
                }
                onReleased: points => {
                    const point = heldTouch(points)
                    if (point)
                        seekInput.releaseGesture(point.x)
                }
                onCanceled: points => { if (heldTouch(points)) seekInput.cancelGesture() }
            }
            background: Rectangle {
                x: seek.leftPadding
                y: 1
                width: seek.availableWidth
                height: seek.height - 2
                color: "transparent"
                radius: 2
                border.color: seek.activeFocus ? surface.deckColor : "transparent"
                border.width: 2
            }
            handle: Rectangle {
                x: seek.leftPadding + seek.visualPosition * (seek.availableWidth - width)
                y: 4
                width: 3
                height: seek.height - 8
                color: surface.canControl ? "#F4FBF6" : "#596664"
                Rectangle { anchors.horizontalCenter: parent.horizontalCenter; y: 0; width: 9; height: 3; color: parent.color }
            }
        }

        Item {
            objectName: "deck" + surface.deckIndex + "LoadFeedback"
            x: 14
            y: parent.height - 20
            width: parent.width - 28
            height: 15
            visible: surface.showingPreparation
            Accessible.role: Accessible.ProgressBar
            Accessible.name: surface.deckName + " preparing " + surface.trackTitle
            Accessible.description: (surface.deck.loadPhaseText || "Preparing audio")
                                    + ". Completed stages: " + (surface.deck.loadCompletedStages || 0)
                                    + " of " + (surface.deck.loadTotalStages || 0)
            Rectangle {
                y: 0
                width: parent.width
                height: 3
                color: "#344240"
                Rectangle {
                    objectName: "deck" + surface.deckIndex + "LoadProgress"
                    width: parent.width * surface.loadProgress
                    height: parent.height
                    color: surface.displayAccent
                }
            }
            Label {
                objectName: "deck" + surface.deckIndex + "LoadStatus"
                y: 4
                width: parent.width - 16
                height: 11
                text: surface.deck.loadPhase === "cancel" ? "CANCELLING…"
                      : (surface.deck.loadCompletedStages || 0) + "/" + (surface.deck.loadTotalStages || 0)
                        + " STAGES · " + (surface.deck.loadPhaseText || "Preparing audio")
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: "#B5CDC9"
                font.family: Brand.ConfluxTheme.monoFont
                font.pixelSize: Brand.ConfluxTheme.textPixels(8)
            }
            BusyIndicator {
                anchors.right: parent.right
                y: 3
                width: 12
                height: 12
                running: surface.showingPreparation && surface.visible
            }
        }

    }

    Column {
        x: surface.width - surface.edge - surface.sideWidth
        y: 43
        width: surface.sideWidth
        spacing: 7
        DeckButton {
            id: browseButton
            focusColor: surface.deckColor
            anchors.horizontalCenter: parent.horizontalCenter
            width: 54
            height: 54
            round: true
            text: "Browse"
            displayText: "≡"
            fontPixelSize: 27
            buttonObjectName: "deck" + surface.deckIndex + "Browse"
            accessibleName: "Browse " + surface.deckName
            onClicked: surface.browseRequested(surface.deckIndex)
        }
        Label { anchors.horizontalCenter: parent.horizontalCenter; text: "BROWSE"; font.family: Brand.ConfluxTheme.displayFont; font.pixelSize: Brand.ConfluxTheme.textPixels(11); color: Brand.ConfluxTheme.text }
        DeckButton {
            id: loadButton
            focusColor: surface.deckColor
            width: parent.width
            height: 44
            text: "LOAD"
            accessibleName: "Choose a file for " + surface.deckName
            onClicked: surface.browseRequested(surface.deckIndex)
        }
        DeckButton {
            id: recoveryButton
            focusColor: surface.deckColor
            width: parent.width
            height: 34
            text: surface.residentHold.configured ? "HOLD" : "SOURCE"
            buttonObjectName: "deck" + surface.deckIndex + "Recovery"
            accessibleName: "Stem recovery controls for " + surface.deckName
            available: Boolean(surface.residentHold.configured) && surface.canControl
            unavailableReason: "Select and approve a recovery range when loading library live stems."
            actionDescription: String(surface.residentHold.text || "No recovery range configured")
            onClicked: residentHoldDialog.open()
        }
    }

    Dialog {
        id: residentHoldDialog
        objectName: "deck" + surface.deckIndex + "RecoveryDialog"
        parent: Overlay.overlay
        anchors.centerIn: parent
        modal: true
        width: Math.min(560, parent.width - 48)
        title: surface.deckName + " stem recovery"
        readonly property string transportRevision: String(surface.residentHold.transportRevision)
        onTransportRevisionChanged: {
            if (opened && (arm.pressPending || resume.pressPending || cancel.pressPending))
                close()
        }
        // A pointer can leave the button and return before release. Qt clears
        // pressed while outside, but that gesture still belongs to the old revision.
        component RecoveryButton: Button {
            property bool pressPending: false
            onPressed: pressPending = true
            onReleased: pressPending = false
            onCanceled: pressPending = false
            onVisibleChanged: if (!visible) pressPending = false
        }
        onVisibleChanged: if (visible && !surface.residentHold.configured) close()
        contentItem: Column {
            enabled: residentHoldDialog.opened
            spacing: 12
            Label {
                objectName: "deck" + surface.deckIndex + "RecoveryStatus"
                text: String(surface.residentHold.text || "No recovery range configured") + "\n" + surface.recoveryDetail
                    + "\nApproved range: " + Number(surface.residentHold.inSeconds || 0).toFixed(6)
                    + " to " + Number(surface.residentHold.outSeconds || 0).toFixed(6) + " seconds."
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                width: residentHoldDialog.availableWidth
                Accessible.name: text
            }
            Label {
                text: "Playback controls turn recovery off. Enable it again when you want this section to repeat. Resume from the held position when stems are ready, at the end of this loop."
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                width: residentHoldDialog.availableWidth
            }
            RecoveryButton {
                id: arm
                objectName: "deck" + surface.deckIndex + "RecoveryArm"
                text: surface.deck.playing ? "ENABLE RECOVERY" : "ENABLE FOR NEXT PLAY"
                enabled: surface.canControl && Boolean(surface.residentHold.configured) && !surface.residentHold.active
                         && surface.residentHold.status !== "Pending"
                onClicked: if (enabled) surface.controller.authorizeResidentHold(surface.deckIndex, surface.sourceId,
                    String(surface.residentHold.outputSession), String(surface.residentHold.rangeId),
                    String(surface.residentHold.sourceGeneration), residentHoldDialog.transportRevision)
                Accessible.name: text + " for " + surface.deckName
            }
            RecoveryButton {
                id: resume
                objectName: "deck" + surface.deckIndex + "RecoveryExit"
                text: "RESUME WHEN STEMS ARE READY"
                enabled: surface.canControl && Boolean(surface.residentHold.active) && !surface.residentHold.exitPending
                         && !surface.residentHold.errorCode
                onClicked: if (enabled) surface.controller.exitResidentHold(surface.deckIndex, surface.sourceId,
                    String(surface.residentHold.outputSession), String(surface.residentHold.rangeId),
                    String(surface.residentHold.sourceGeneration), residentHoldDialog.transportRevision)
                Accessible.name: "Return " + surface.deckName + " from the held position when stems are ready, at the end of this loop"
                Accessible.description: surface.residentHold.errorCode
                    ? "Live stems reported an error. Use playback controls to turn recovery off."
                    : "Resume from the held position when stems are ready, at the end of this loop."
            }
            RecoveryButton {
                id: cancel
                objectName: "deck" + surface.deckIndex + "RecoveryCancel"
                text: "TURN RECOVERY OFF"
                enabled: surface.canControl && Boolean(surface.residentHold.configured)
                onClicked: if (enabled) surface.controller.cancelResidentHold(surface.deckIndex, surface.sourceId,
                    String(surface.residentHold.outputSession), String(surface.residentHold.rangeId),
                    String(surface.residentHold.sourceGeneration), residentHoldDialog.transportRevision)
                Accessible.name: "Turn stem recovery off for " + surface.deckName
            }
        }
        standardButtons: Dialog.Close
    }

    Label {
        x: surface.edge
        y: surface.hotCueTop - 16
        text: surface.deck.stemBank ? "STEM LEVELS" : "HOT CUE"
        font.family: Brand.ConfluxTheme.displayFont
        font.pixelSize: Brand.ConfluxTheme.textPixels(10)
        font.letterSpacing: 1
        color: Brand.ConfluxTheme.muted
    }
    Row {
        x: surface.edge
        y: surface.hotCueTop
        visible: Boolean(surface.deck.loaded) && Boolean(surface.deck.stemBank)
        spacing: 5
        Repeater {
            id: stemSliders
            model: ["DRUMS", "BASS", "OTHER", "VOCALS"]
            Slider {
                id: stemLevel
                required property int index
                required property string modelData
                objectName: "deck" + surface.deckIndex + "Stem" + index + "Gain"
                width: (surface.width - 2 * surface.edge - 15) / 4
                height: 44
                leftPadding: 7
                rightPadding: 7
                topPadding: 0
                bottomPadding: 0
                from: 0
                to: 1
                readonly property real minimumValue: Math.min(from, to)
                readonly property real maximumValue: Math.max(from, to)
                stepSize: 0.01
                enabled: surface.canControl
                Accessible.name: surface.deckName + " " + modelData.toLowerCase() + " stem gain"
                Accessible.description: "Level from zero to one. Muted stems keep the shared track position."
                function accessibleIncreaseAction() { requestStep(stepSize) }
                function accessibleDecreaseAction() { requestStep(-stepSize) }
                function requestStep(delta) {
                    if (enabled && surface.deck.stemBank)
                        surface.controller.setStemGain(surface.deckIndex, index, delta, true)
                }
                Keys.onPressed: event => surface.stepHorizontal(stemLevel, event)
                Keys.onReleased: event => surface.releaseStepKey(event)
                property bool inputReady: false
                property bool restoringAcknowledgement: false
                property real acknowledgedValue: 1
                property bool discardDrag: false
                function cancelDrag() {
                    if (pressed) {
                        discardDrag = true
                        refreshAccepted()
                    }
                }
                Connections {
                    target: surface
                    function onSourceIdChanged() { stemLevel.cancelDrag() }
                    function onSourceGenerationChanged() { stemLevel.cancelDrag() }
                }
                function refreshAccepted() {
                    const current = surface.controller.decks[surface.deckIndex] || ({})
                    const gains = current.stemGains || []
                    const gain = gains.length === 4 ? Number(gains[index]) : 1
                    const previousGuard = restoringAcknowledgement
                    restoringAcknowledgement = true
                    acknowledgedValue = Number.isFinite(gain) ? Math.max(0, Math.min(1, gain)) : 1
                    if (!pressed || discardDrag)
                        value = acknowledgedValue
                    restoringAcknowledgement = previousGuard
                }
                onValueChanged: {
                    if (!inputReady || restoringAcknowledgement)
                        return
                    const candidate = value
                    restoringAcknowledgement = true
                    if (!discardDrag && surface.canControl && surface.deck.stemBank && Number.isFinite(candidate)
                        && (pressed || Math.abs(candidate - acknowledgedValue) > 1e-9))
                        surface.controller.setStemGain(surface.deckIndex, index, candidate)
                    refreshAccepted()
                    restoringAcknowledgement = false
                }
                onPressedChanged: {
                    if (!pressed) {
                        discardDrag = false
                        refreshAccepted()
                    }
                }
                Component.onCompleted: { inputReady = true; refreshAccepted() }
                Connections {
                    target: surface.controller
                    function onStateChanged() { stemLevel.refreshAccepted() }
                }
                background: Rectangle {
                    x: stemLevel.leftPadding
                    width: stemLevel.availableWidth
                    height: stemLevel.height
                    radius: 3
                    color: "transparent"
                    border.width: stemLevel.activeFocus ? 2 : 0
                    border.color: surface.deckColor
                    Label {
                        anchors.horizontalCenter: parent.horizontalCenter
                        y: 1
                        text: stemLevel.modelData + " " + Math.round(stemLevel.value * 100) + "%"
                        font.family: Brand.ConfluxTheme.monoFont
                        font.pixelSize: Brand.ConfluxTheme.textPixels(9)
                        color: stemLevel.enabled ? Brand.ConfluxTheme.text : Brand.ConfluxTheme.muted
                    }
                    Rectangle {
                        y: 30
                        width: parent.width
                        height: 4
                        color: Brand.ConfluxTheme.divider
                        Rectangle {
                            width: stemLevel.visualPosition * parent.width
                            height: parent.height
                            color: surface.deckColor
                            opacity: stemLevel.enabled ? 1 : 0.4
                        }
                    }
                }
                handle: Rectangle {
                    x: stemLevel.leftPadding + stemLevel.visualPosition * (stemLevel.availableWidth - width)
                    y: 23
                    width: 10
                    height: 18
                    radius: 2
                    color: Brand.ConfluxTheme.raised
                    border.width: 2
                    border.color: surface.deckColor
                    opacity: stemLevel.enabled ? 1 : 0.4
                }
            }
        }
    }
    DeckButton {
        id: deleteButton
        focusColor: surface.deckColor
        x: surface.width - surface.edge - width
        y: surface.hotCueTop - 22
        width: 64; height: 20; fontPixelSize: 9
        visible: !Boolean(surface.deck.stemBank)
        buttonObjectName: "deck" + surface.deckIndex + "HotCueDelete"
        text: "DELETE"
        displayText: surface.hotCueDeleteMode ? "CANCEL" : text
        accessibleToggle: true
        accessibleName: surface.deckName + " hot cue Delete mode"
        indicatorColor: Brand.ConfluxTheme.warning
        indicatorOn: surface.hotCueDeleteMode
        available: visible && surface.canControl && !surface.deck.sourceReadError
        onAvailableChanged: if (!available) surface.hotCueDeleteMode = false
        actionDescription: surface.hotCueDeleteMode ? "Delete is on. Choose one stored hot-cue pad or activate this button again to cancel."
                                                   : "Turn on Delete, then choose a stored hot-cue pad to clear it without moving playback."
        unavailableReason: "Load a track and wait for audio output before editing hot cues."
        onPressed: surface.hotCueDeleteMode = !surface.hotCueDeleteMode
    }
    Row {
        x: surface.edge
        y: surface.hotCueTop
        visible: !Boolean(surface.deck.stemBank)
        spacing: 5
        Repeater {
            id: hotCuePads
            model: 8
            DeckButton {
                focusColor: surface.deckColor
                required property int index
                width: (surface.width - 2 * surface.edge - 35) / 8
                height: 36
                text: String.fromCharCode(65 + index)
                indicatorColor: surface.deckColor
                readonly property var point: surface.hotCues[index] || ({})
                readonly property bool pointSet: Boolean(point.set)
                buttonObjectName: "deck" + surface.deckIndex + "HotCue" + index
                accessibleName: surface.deckName + " hot cue " + text
                indicatorOn: pointSet
                available: visible && surface.canControl && !surface.deck.sourceReadError
                    && (surface.hotCueDeleteMode ? pointSet : pointSet ||
                        (!surface.loop.active && !surface.scratchBusy
                         && surface.deck.positionSeconds < surface.deck.durationSeconds))
                actionDescription: surface.scratchBusy && !available ? unavailableReason
                    : surface.hotCueDeleteMode ? "Delete stored hot cue " + text + " without changing playback."
                    : pointSet ? "Play from hot cue " + text + " at " + Number(point.seconds).toFixed(3) + " seconds."
                    : "Set hot cue " + text + " at the current source sample. Cues stay with this loaded track until replacement."
                unavailableReason: !surface.canControl ? "Load a track and wait for audio output."
                    : surface.deck.sourceReadError ? "This source has an audio read error."
                    : surface.hotCueDeleteMode ? "This pad has no stored hot cue to delete."
                    : "Exit the active loop or vinyl gesture and choose a position before the track ends to set a point cue."
                onPressed: {
                    if (surface.hotCueDeleteMode) {
                        if (surface.controller.clearHotCue(surface.deckIndex, index))
                            surface.hotCueDeleteMode = false
                    } else {
                        surface.controller.hotCue(surface.deckIndex, index)
                    }
                }
            }
        }
    }
    Row {
        x: surface.edge
        y: surface.loopTop
        spacing: 5
        DeckButton {
            id: loopInButton
            focusColor: surface.deckColor
            width: 44; height: 36; text: "IN"
            buttonObjectName: "deck" + surface.deckIndex + "LoopIn"
            accessibleName: surface.deckName + " loop IN"
            indicatorColor: Brand.ConfluxTheme.warning
            indicatorOn: Boolean(surface.loop.inSet)
            available: surface.canLoop && surface.deck.positionSeconds < surface.deck.durationSeconds
            actionDescription: surface.scratchBusy ? surface.scratchHint
                               : "Capture the loop start at the current audio position and prepare up to 64 seconds."
            unavailableReason: surface.scratchBusy ? surface.scratchHint
                               : "Manual loops require ready prepared audio and a position before the track ends."
            onPressed: surface.controller.loopIn(surface.deckIndex)
        }
        DeckButton {
            id: loopOutButton
            focusColor: surface.deckColor
            width: 44; height: 36; text: "OUT"
            buttonObjectName: "deck" + surface.deckIndex + "LoopOut"
            accessibleName: surface.deckName + " loop OUT"
            indicatorColor: Brand.ConfluxTheme.warning
            indicatorOn: Boolean(surface.loop.outSet)
            available: surface.canLoop && surface.deck.playing && Boolean(surface.loop.ready)
                       && !surface.loop.outSet && surface.deck.positionSeconds >= surface.loop.minimumOutSeconds
                       && surface.deck.positionSeconds <= surface.loop.limitSeconds
            actionDescription: surface.scratchBusy ? surface.scratchHint
                               : "Capture the current audio position as the loop end and repeat from IN."
            unavailableReason: surface.scratchBusy ? surface.scratchHint
                               : "Set IN, wait for preparation, then press OUT during playback within the prepared range."
            onPressed: surface.controller.loopOut(surface.deckIndex)
        }
        DeckButton {
            id: loopToggleButton
            focusColor: surface.deckColor
            width: 62; height: 36; text: "RELOOP"
            displayText: surface.loop.active ? "EXIT" : "RELOOP"
            buttonObjectName: "deck" + surface.deckIndex + "LoopToggle"
            accessibleName: surface.deckName + (surface.loop.active ? " loop EXIT" : " RELOOP")
            indicatorColor: Brand.ConfluxTheme.warning
            indicatorOn: Boolean(surface.loop.active)
            available: surface.canLoop && Boolean(surface.loop.ready) && Boolean(surface.loop.outSet)
            actionDescription: surface.scratchBusy ? surface.scratchHint
                               : surface.loop.active ? "Exit the loop and continue past OUT without jumping."
                               : "Start the stored loop again from IN."
            unavailableReason: surface.scratchBusy ? surface.scratchHint
                               : "Set a prepared IN and OUT loop before using RELOOP or EXIT."
            onPressed: surface.controller.loopToggle(surface.deckIndex)
        }
        DeckButton {
            id: vocalCue
            focusColor: surface.deckColor
            width: 95; height: 36; fontPixelSize: 10
            visible: Boolean(surface.deck.stemBank) && !surface.liveStems
            readonly property real nextSeconds: Number(surface.deck.nextVocalEntrySeconds)
            readonly property bool hasEntry: Number.isFinite(nextSeconds) && nextSeconds >= 0
            buttonObjectName: "deck" + surface.deckIndex + "NextVocalEntry"
            text: "NEXT VOCAL"
            displayText: hasEntry ? text + "\n≈ " + surface.timeText(nextSeconds)
                                   + "." + Math.round(nextSeconds * 10) % 10 : text
            accessibleName: surface.deckName + " next estimated vocal cue"
            available: visible && surface.canControl && hasEntry && !surface.deck.sourceReadError
                       && !surface.scratchBusy
            actionDescription: available ? "Jump to the estimated vocal entry at " + nextSeconds.toFixed(2)
                                           + " seconds without changing play or pause." : unavailableReason
            unavailableReason: !surface.canControl ? "Wait for audio output."
                               : surface.deck.sourceReadError ? "The track could not be read."
                               : surface.scratchBusy ? "Finish scratching before jumping to a vocal cue."
                               : "No later vocal entry was detected."
            onPressed: surface.controller.jumpToNextVocalEntry(surface.deckIndex, surface.sourceId, surface.sourceGeneration)
        }
        DeckButton { visible: !vocalCue.visible; focusColor: surface.deckColor; width: 45; height: 36; text: "CALL ◀"; fontPixelSize: 9; available: false; unavailableReason: "Memory cue navigation is not implemented." }
        DeckButton { visible: !vocalCue.visible; focusColor: surface.deckColor; width: 45; height: 36; text: "CALL ▶"; fontPixelSize: 9; available: false; unavailableReason: "Memory cue navigation is not implemented." }
    }
    Label {
        objectName: "deck" + surface.deckIndex + "LoopStatus"
        x: surface.edge
        y: surface.loopTop + 39
        width: surface.width - 2 * surface.edge - 75
        height: 15
        text: surface.scratchBusy ? "LOOP / FINISH SCRATCHING"
              : surface.loop.errorCode ? "LOOP CACHE ERROR / RELOAD OR SET IN"
              : !surface.loop.supported ? "MANUAL LOOP / PREPARED AUDIO"
              : !surface.loop.inSet ? "MANUAL LOOP / SET IN"
              : !surface.loop.ready ? "LOOP / PREPARING IN"
              : surface.loop.outSet ? (surface.loop.active ? "LOOP " : "RELOOP ")
                    + surface.timeText(surface.loop.inSeconds) + " – " + surface.timeText(surface.loop.outSeconds)
              : surface.deck.positionSeconds > surface.loop.limitSeconds ? "IN RANGE ENDED / SET IN AGAIN"
              : surface.deck.positionSeconds < surface.loop.minimumOutSeconds ? "IN SET / WAIT FOR OUT"
              : "IN " + surface.timeText(surface.loop.inSeconds) + " / OUT READY"
        color: surface.loop.active ? Brand.ConfluxTheme.warning : Brand.ConfluxTheme.muted
        font.family: Brand.ConfluxTheme.monoFont
        font.pixelSize: Brand.ConfluxTheme.textPixels(9)
        elide: Text.ElideRight
        Accessible.name: surface.deckName + " " + text
    }
    DeckButton {
        id: masterTempoButton
        focusColor: surface.deckColor
        x: surface.width - surface.edge - 66
        y: surface.loopTop
        width: 66
        height: 36
        text: "MASTER\nTEMPO"
        buttonObjectName: "deck" + surface.deckIndex + "MasterTempo"
        accessibleToggle: true
        accessibleName: surface.deckName + " Master Tempo, " + (indicatorOn ? "on" : "off")
        fontPixelSize: 9
        indicatorColor: Brand.ConfluxTheme.warning
        indicatorOn: Boolean(surface.tempoState.keyLock)
        available: surface.canTempo
        actionDescription: surface.scratchBusy ? surface.scratchHint
                           : "On: changing BPM keeps the original pitch. Off: faster playback raises pitch and slower playback lowers it."
        toolTipText: "MASTER TEMPO · " + (surface.tempoState.keyLock ? "ON: pitch stays the same as BPM changes."
                                                                      : "OFF: pitch rises or falls with BPM. Press to preserve pitch.")
        unavailableReason: surface.scratchBusy ? surface.scratchHint
                           : surface.residentHold.active ? "Leave recovery before changing Master Tempo."
                           : "Master Tempo requires ready audio without a cue preview or read error."
        onPressed: surface.controller.toggleMasterTempo(surface.deckIndex)
    }

    Item {
        id: jog
        objectName: "deck" + surface.deckIndex + "Jog"
        x: (surface.width - width) / 2
        y: surface.jogTop
        width: surface.jogDiameter
        height: width
        enabled: surface.canControl
        activeFocusOnTab: true
        readonly property var hostWindow: jog.Window.window
        readonly property real value: Number(surface.deck.positionSeconds) || 0
        readonly property real minimumValue: 0
        readonly property real maximumValue: Number(surface.deck.durationSeconds) || 0
        readonly property real stepSize: 0.01
        Accessible.role: Accessible.Dial
        Accessible.focusable: true
        Accessible.name: surface.deckName + " vinyl scratch and jog search"
        Accessible.description: (surface.canScratch
            ? "Hold to stop the prepared audio; drag clockwise or counterclockwise to scratch raw track audio at two source seconds per turn. Release to restore the previous play or pause request and selected BPM and Master Tempo."
            : surface.scratchUnavailableReason)
            + " Arrow keys or wheel remain track search: ten milliseconds, or one second with Shift."
        Accessible.onIncreaseAction: jog.step(480)
        Accessible.onDecreaseAction: jog.step(-480)
        function step(frames) {
            // A search action terminates a held pointer transaction first.
            jogInput.finishScratch()
            return surface.canControl && surface.controller.jogFrames(surface.deckIndex, frames)
        }
        Keys.onPressed: event => {
            if (event.key === Qt.Key_Escape && jogInput.scratchToken.length > 0) {
                jogInput.finishScratch()
                event.accepted = true
                return
            }
            if (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))
                return
            let direction = 0
            if (event.key === Qt.Key_Right || event.key === Qt.Key_Up)
                direction = 1
            else if (event.key === Qt.Key_Left || event.key === Qt.Key_Down)
                direction = -1
            if (direction && surface.acceptStepKey(event))
                jog.step(direction * ((event.modifiers & Qt.ShiftModifier) ? 48000 : 480))
        }
        Keys.onReleased: event => surface.releaseStepKey(event)
        Rectangle {
            anchors.fill: parent
            radius: width / 2
            border.width: 1
            border.color: Brand.ConfluxTheme.dark ? "#77828B" : "#697276"
            gradient: Gradient {
                GradientStop { position: 0; color: Brand.ConfluxTheme.dark ? "#68727C" : "#CDD0CC" }
                GradientStop { position: 0.28; color: Brand.ConfluxTheme.dark ? "#272E36" : "#7E878C" }
                GradientStop { position: 0.72; color: Brand.ConfluxTheme.dark ? "#14191F" : "#9AA1A0" }
                GradientStop { position: 1; color: Brand.ConfluxTheme.dark ? "#68737E" : "#DBDED8" }
            }
        }
        Rectangle {
            anchors.fill: parent
            radius: width / 2
            color: "transparent"
            border.width: 3
            border.color: jog.activeFocus ? surface.deckColor : "transparent"
        }
        Canvas {
            id: knurl
            anchors.fill: parent
            onWidthChanged: requestPaint()
            onHeightChanged: requestPaint()
            onPaint: {
                const ctx = getContext("2d")
                ctx.reset()
                const radius = width / 2
                ctx.strokeStyle = Brand.ConfluxTheme.dark ? "#14191F" : "#5A6268"
                ctx.lineWidth = Math.max(2, width / 110)
                for (let index = 0; index < 72; ++index) {
                    const angle = index * Math.PI * 2 / 72
                    ctx.beginPath()
                    ctx.moveTo(radius + Math.cos(angle) * radius * 0.91, radius + Math.sin(angle) * radius * 0.91)
                    ctx.lineTo(radius + Math.cos(angle) * radius * 0.985, radius + Math.sin(angle) * radius * 0.985)
                    ctx.stroke()
                }
            }
        }
        Rectangle {
            anchors.fill: parent
            anchors.margins: parent.width * 0.065
            radius: width / 2
            border.color: "#76838A"
            border.width: 2
            gradient: Gradient {
                GradientStop { position: 0; color: "#252B31" }
                GradientStop { position: 0.45; color: "#0B0F14" }
                GradientStop { position: 1; color: "#151B22" }
            }
            Rectangle { anchors.fill: parent; anchors.margins: 11; radius: width / 2; color: "transparent"; border.color: "#2A353B" }
        }
        Rectangle {
            anchors.centerIn: parent
            // Reserve the longest status so the ring stays still as playback changes.
            // Leave room for the four-pixel playing border and two pixels of padding.
            width: Math.max(parent.width * 0.37,
                            Math.hypot(widestStatus.advanceWidth, readout.implicitHeight) + 12)
            height: width
            radius: width / 2
            color: "#071014"
            border.color: surface.displayAccent
            border.width: surface.playIndicatorOn ? 4 : 2
            TextMetrics { id: widestStatus; font: jogStatus.font; text: "END OF TRACK" }
            Column {
                id: readout
                anchors.centerIn: parent
                spacing: 4
                Label { anchors.horizontalCenter: parent.horizontalCenter; text: surface.deckName.toUpperCase(); color: surface.displayAccent; font.family: Brand.ConfluxTheme.displayFont; font.pixelSize: Brand.ConfluxTheme.textPixels(12) }
                Label { anchors.horizontalCenter: parent.horizontalCenter; text: surface.deck.loaded ? surface.timeText(surface.deck.positionSeconds) : "—:—"; color: "#EFF8F6"; font.family: Brand.ConfluxTheme.monoFont; font.pixelSize: Brand.ConfluxTheme.textPixels(jog.width >= 330 ? 23 : 17) }
                Label { id: jogStatus; anchors.horizontalCenter: parent.horizontalCenter; text: surface.transportStatus; color: "#9DB1B0"; font.family: Brand.ConfluxTheme.monoFont; font.pixelSize: Brand.ConfluxTheme.textPixels(8) }
            }
        }
        MouseArea {
            id: jogInput
            objectName: "deck" + surface.deckIndex + "ScratchInput"
            anchors.fill: parent
            hoverEnabled: true
            acceptedButtons: Qt.LeftButton
            preventStealing: true
            property string scratchToken: ""
            property int touchId: -1
            property string gestureSourceId: ""
            property string gestureSourceGeneration: ""
            property bool dragging: false
            property bool angleValid: false
            property real previousAngle: 0
            property real cumulativeFrames: 0
            property real lastSentFrames: 0
            function radiusAt(x, y) { return Math.hypot(x - width / 2, y - height / 2) }
            function ownerCurrent() {
                const current = surface.controller.decks[surface.deckIndex] || ({})
                return gestureSourceId === String(current.sourceId || "")
                    && gestureSourceGeneration === String(current.sourceGeneration || "0")
            }
            function finishScratch() {
                const token = scratchToken
                // Clear before invoking a synchronous controller notification.
                scratchToken = ""
                touchId = -1
                dragging = false
                angleValid = false
                cumulativeFrames = 0
                lastSentFrames = 0
                gestureSourceId = ""
                gestureSourceGeneration = ""
                if (token.length > 0)
                    surface.controller.endScratch(surface.deckIndex, token)
                // Queue-full release retry belongs to the source/token-bound controller.
            }
            function moveAt(x, y) {
                if (!dragging || scratchToken.length === 0)
                    return
                if (!ownerCurrent() || !surface.canScratch) {
                    finishScratch()
                    return
                }
                if (radiusAt(x, y) < width * 0.15) {
                    angleValid = false
                    return
                }
                const next = Math.atan2(y - height / 2, x - width / 2)
                let angle = next - previousAngle
                previousAngle = next
                if (!angleValid) {
                    angleValid = true
                    return
                }
                if (angle > Math.PI)
                    angle -= 2 * Math.PI
                else if (angle < -Math.PI)
                    angle += 2 * Math.PI
                cumulativeFrames += angle * 96000 / (2 * Math.PI)
                const frames = Math.trunc(cumulativeFrames)
                if (!Number.isSafeInteger(frames)) {
                    finishScratch()
                    return
                }
                if (frames === lastSentFrames)
                    return
                lastSentFrames = frames
                if (!surface.controller.moveScratch(surface.deckIndex, scratchToken, frames))
                    finishScratch()
            }
            function beginAt(x, y, pointId) {
                if (scratchToken.length > 0 || touchId >= 0 || !surface.canScratch || radiusAt(x, y) > width / 2)
                    return false
                touchId = pointId
                jog.forceActiveFocus(Qt.MouseFocusReason)
                const current = surface.controller.decks[surface.deckIndex] || ({})
                const source = String(current.sourceId || "")
                const generation = String(current.sourceGeneration || "0")
                const angle = Math.atan2(y - height / 2, x - width / 2)
                const validAngle = radiusAt(x, y) >= width * 0.15
                const token = surface.controller.beginScratch(surface.deckIndex)
                if (typeof token !== "string" || token.length === 0) {
                    touchId = -1
                    return false
                }
                scratchToken = token
                gestureSourceId = source
                gestureSourceGeneration = generation
                dragging = true
                cumulativeFrames = 0
                lastSentFrames = 0
                previousAngle = angle
                angleValid = validAngle
                // Begin may synchronously replace or disable the source.
                const contactStillHeld = pointId >= 0 ? touchId === pointId : pressed && jog.activeFocus
                if (!contactStillHeld || !surface.canScratch || !ownerCurrent()
                    || !jog.hostWindow || !jog.hostWindow.active)
                    finishScratch()
                return true
            }
            onPressed: mouse => { mouse.accepted = beginAt(mouse.x, mouse.y, -1) }
            onPositionChanged: mouse => { if (pressed && touchId < 0) moveAt(mouse.x, mouse.y) }
            onReleased: mouse => {
                if (touchId < 0) {
                    moveAt(mouse.x, mouse.y)
                    finishScratch()
                }
            }
            onCanceled: { if (touchId < 0) finishScratch() }
            onEnabledChanged: { if (!enabled) finishScratch() }
            onVisibleChanged: { if (!visible) finishScratch() }
            Component.onDestruction: finishScratch()
            onWheel: wheel => {
                const steps = wheel.pixelDelta.y ? wheel.pixelDelta.y / 40 : wheel.angleDelta.y / 120
                if (!steps) {
                    wheel.accepted = false
                    return
                }
                jog.forceActiveFocus(Qt.MouseFocusReason)
                const frames = Math.round(steps * ((wheel.modifiers & Qt.ShiftModifier) ? 48000 : 480))
                if (frames)
                    jog.step(frames)
                wheel.accepted = true
            }
        }
        MultiPointTouchArea {
            objectName: "deck" + surface.deckIndex + "ScratchTouch"
            // Keep the accepted contact without grabbing another deck's held CUE.
            anchors.fill: parent
            mouseEnabled: false
            enabled: surface.canScratch
            onPressed: points => {
                for (const point of points) {
                    if (jogInput.beginAt(point.x, point.y, point.pointId))
                        break
                }
            }
            function heldTouch(points) {
                for (const point of points) {
                    if (point.pointId === jogInput.touchId)
                        return point
                }
                return null
            }
            onUpdated: points => {
                const point = heldTouch(points)
                if (point)
                    jogInput.moveAt(point.x, point.y)
            }
            onReleased: points => {
                const point = heldTouch(points)
                if (point) {
                    jogInput.moveAt(point.x, point.y)
                    jogInput.finishScratch()
                }
            }
            onCanceled: points => { if (heldTouch(points)) jogInput.finishScratch() }
        }
        onActiveFocusChanged: { if (!activeFocus && jogInput.touchId < 0) jogInput.finishScratch() }
        onHostWindowChanged: { if ((!hostWindow || !hostWindow.active) && jogInput) jogInput.finishScratch() }
        Connections {
            target: jog.hostWindow
            function onActiveChanged() { if (!jog.hostWindow || !jog.hostWindow.active) jogInput.finishScratch() }
            function onVisibleChanged() { if (!jog.hostWindow || !jog.hostWindow.visible) jogInput.finishScratch() }
        }
        Connections {
            target: surface.controller
            function onStateChanged() {
                if (jogInput.scratchToken.length > 0 && !jogInput.ownerCurrent())
                    jogInput.finishScratch()
            }
        }
        ToolTip.visible: jogInput.containsMouse && !jogInput.pressed
        ToolTip.delay: 650
        ToolTip.text: surface.canScratch
            ? "VINYL · Raw scratch while held · Release to resume selected BPM/Master Tempo · Arrows/wheel: search"
            : "VINYL UNAVAILABLE · " + surface.scratchUnavailableReason + " Arrows/wheel: search"
    }

    Column {
        x: surface.edge
        y: surface.height - 151
        spacing: 10
        DeckButton {
            focusColor: surface.deckColor
            id: cue
            property bool acceptedCue: false
            width: 56
            height: 56
            round: true
            text: "CUE"
            buttonObjectName: "deck" + surface.deckIndex + "Cue"
            accessibleName: "Cue " + surface.deckName
            holdAction: true
            indicatorColor: Brand.ConfluxTheme.warning
            indicatorOn: surface.canControl && (Boolean(surface.deck.cueHeld) || Boolean(surface.deck.cuePreview)
                         || (!surface.deck.playing && Math.abs(Number(surface.deck.positionSeconds)
                                                               - Number(surface.deck.cueSeconds)) < 1 / 48000))
            available: surface.canControl
            unavailableReason: "Load a track and wait for audio output to use CUE."
            actionDescription: "Cue point " + surface.timeText(surface.deck.cueSeconds)
                               + ". Set while paused; return while playing. Hold to preview; release to return."
            function releaseCue() {
                if (!acceptedCue)
                    return
                acceptedCue = false
                surface.controller.cueRelease(surface.deckIndex)
            }
            onPressed: {
                if (acceptedCue || !surface.canControl)
                    return
                if (!surface.controller.cuePress(surface.deckIndex))
                    return
                acceptedCue = true
                // A synchronous controller update may have disabled/canceled
                // the physical press before cuePress returned its acceptance.
                if (!held || !surface.canControl)
                    releaseCue()
            }
            onReleased: releaseCue()
            onCanceled: releaseCue()
        }
        DeckButton {
            id: playButton
            focusColor: surface.deckColor
            width: 56
            height: 56
            round: true
            readonly property bool stoppingAtEnd: surface.atTrackEnd && Boolean(surface.deck.playing)
            text: stoppingAtEnd ? "Stop" : surface.deck.playing ? "Pause" : "Play"
            displayText: stoppingAtEnd ? "■" : surface.deck.playing ? "Ⅱ" : "▶"
            fontPixelSize: 22
            buttonObjectName: "deck" + surface.deckIndex + "Play"
            accessibleName: text + " " + surface.deckName + (stoppingAtEnd ? " at end of track" : "")
            indicatorColor: Brand.ConfluxTheme.success
            indicatorOn: surface.playIndicatorOn
            available: surface.canControl
            unavailableReason: "Load a track and wait for audio output to use playback."
            actionDescription: "Playback status is " + surface.transportStatus.toLowerCase() + ". "
                + (!available ? unavailableReason
                   : stoppingAtEnd ? "Clear the play request and leave the cursor at the end of the track."
                   : surface.deck.playing ? "Pause playback." : "Start playback.")
            onPressed: surface.controller.togglePlaying(surface.deckIndex)
        }
        Label { anchors.horizontalCenter: parent.horizontalCenter; text: "PLAY / PAUSE"; color: Brand.ConfluxTheme.muted; font.family: Brand.ConfluxTheme.displayFont; font.pixelSize: Brand.ConfluxTheme.textPixels(9) }
    }

    Item {
        id: tempoRail
        x: surface.width - surface.edge - 48
        y: surface.jogTop + 5
        width: 48
        readonly property string recoveryHint: "Leave recovery before changing BPM."
        height: Math.max(180, surface.height - y - 53)
        Label { anchors.horizontalCenter: parent.horizontalCenter; text: "BPM"; color: Brand.ConfluxTheme.muted; font.family: Brand.ConfluxTheme.displayFont; font.pixelSize: Brand.ConfluxTheme.textPixels(10) }
        Slider {
            id: tempo
            objectName: "deck" + surface.deckIndex + "Tempo"
            anchors.horizontalCenter: parent.horizontalCenter
            y: 25
            width: 44
            height: parent.height - 112
            orientation: Qt.Vertical
            // A descending range gives the CDJ's downward-positive native drag.
            from: 1
            to: 0
            // Qt 6.4's accessibility bridge reads these range properties.
            readonly property real minimumValue: Math.min(from, to)
            readonly property real maximumValue: Math.max(from, to)
            stepSize: .1
            live: true
            focusPolicy: Qt.StrongFocus
            enabled: surface.canTempo && surface.hasReferenceBpm
            opacity: enabled ? 1 : .48
            Accessible.name: surface.deckName + " tempo BPM"
            Accessible.description: surface.scratchBusy ? surface.scratchHint
                                    : surface.residentHold.active ? tempoRail.recoveryHint
                                    : "BPM within six percent of the reference. Down increases speed; up decreases it. Arrows change 0.1 BPM, Shift changes 1 BPM. Master Tempo keeps musical pitch; Reset restores reference BPM."
            property bool restoringAcknowledgement: false
            property real acknowledgedValue: 0
            // An atomic load can leave the native slider pressed across tracks.
            property bool discardDrag: false
            function cancelDrag() {
                if (pressed) {
                    discardDrag = true
                    restoreAccepted()
                }
            }
            Connections {
                target: surface
                function onSourceIdChanged() { tempo.cancelDrag() }
                function onSourceGenerationChanged() { tempo.cancelDrag() }
            }
            function sameBpm(a, b) {
                return Number.isFinite(a) && Number.isFinite(b) && Math.abs(a - b) <= 1e-9
            }
            function restoreAccepted() {
                if (pressed && !discardDrag)
                    return
                const previousGuard = restoringAcknowledgement
                restoringAcknowledgement = true
                value = acknowledgedValue
                restoringAcknowledgement = previousGuard
            }
            function requestBpm(bpm) {
                if (surface.canTempo && surface.hasReferenceBpm && Number.isFinite(bpm))
                    surface.controller.setTempoBpm(surface.deckIndex, Math.max(minimumValue, Math.min(maximumValue, bpm)))
            }
            // Override the Slider's existing accessibility actions by name.
            function accessibleIncreaseAction() { requestStep(stepSize) }
            function accessibleDecreaseAction() { requestStep(-stepSize) }
            function requestStep(delta) {
                if (enabled)
                    surface.controller.setTempoBpm(surface.deckIndex, delta, true)
            }
            Keys.priority: Keys.BeforeItem
            Keys.onPressed: event => {
                if (event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))
                    return
                const step = (event.modifiers & Qt.ShiftModifier) ? 1 : .1
                let delta = 0
                if (event.key === Qt.Key_Down || event.key === Qt.Key_Right)
                    delta = step
                else if (event.key === Qt.Key_Up || event.key === Qt.Key_Left)
                    delta = -step
                else if (event.key === Qt.Key_PageDown)
                    delta = 1
                else if (event.key === Qt.Key_PageUp)
                    delta = -1
                else if (event.key !== Qt.Key_Home && event.key !== Qt.Key_End)
                    return
                if (!surface.acceptStepKey(event))
                    return
                if (delta)
                    requestStep(delta)
                else
                    requestBpm(event.key === Qt.Key_Home ? minimumValue : maximumValue)
            }
            Keys.onReleased: event => surface.releaseStepKey(event)
            onValueChanged: {
                if (restoringAcknowledgement)
                    return
                if (discardDrag || !Number.isFinite(value)) {
                    restoreAccepted()
                    return
                }
                if (pressed) {
                    requestBpm(value)
                } else if (!sameBpm(value, acknowledgedValue)) {
                    const candidate = value
                    restoringAcknowledgement = true
                    requestBpm(candidate)
                    value = acknowledgedValue
                    restoringAcknowledgement = false
                }
            }
            onPressedChanged: {
                if (!pressed) {
                    discardDrag = false
                    restoreAccepted()
                }
            }
            background: Item {
                x: 0
                y: tempo.topPadding
                width: tempo.width
                height: tempo.availableHeight
                Rectangle { anchors.horizontalCenter: parent.horizontalCenter; width: 5; height: parent.height; color: Brand.ConfluxTheme.dark ? "#080C10" : "#7A8284"; border.color: Brand.ConfluxTheme.divider }
                Repeater {
                    model: 11
                    Rectangle {
                        required property int index
                        x: index === 5 ? 0 : 7
                        y: index * (parent.height - 1) / 10
                        width: index === 5 ? 15 : 8
                        height: 1
                        color: Brand.ConfluxTheme.muted
                    }
                }
            }
            handle: Rectangle {
                x: 3
                y: tempo.topPadding + tempo.visualPosition * (tempo.availableHeight - height)
                width: tempo.width - 6
                height: 19
                radius: 2
                color: Brand.ConfluxTheme.raised
                border.width: tempo.activeFocus ? 2 : 1
                border.color: tempo.activeFocus ? surface.deckColor : Brand.ConfluxTheme.controlBorder
                Rectangle { anchors.horizontalCenter: parent.horizontalCenter; y: parent.height / 2; width: parent.width - 5; height: 1; color: Brand.ConfluxTheme.muted }
            }
        }
        Label {
            objectName: "deck" + surface.deckIndex + "TempoValue"
            anchors.horizontalCenter: parent.horizontalCenter
            y: parent.height - 84
            text: surface.hasReferenceBpm ? surface.acknowledgedBpm.toFixed(1) : "—"
            textFormat: Text.PlainText
            color: Brand.ConfluxTheme.text
            font.family: Brand.ConfluxTheme.monoFont
            font.pixelSize: Brand.ConfluxTheme.textPixels(9)
        }
        Label {
            objectName: "deck" + surface.deckIndex + "TempoStatus"
            anchors.horizontalCenter: parent.horizontalCenter
            y: parent.height - 68
            text: surface.residentHold.active ? "RECOVERY"
                  : surface.tempoState.errorCode ? (surface.tempoState.active ? "ERROR / RESET" : "TEMPO ERROR")
                  : surface.scratchBusy ? "SCRATCH"
                  : !surface.tempoState.supported ? "UNAVAILABLE"
                  : surface.tempoState.pending ? "PENDING"
                  : surface.tempoState.finished ? "FINISHED"
                  : surface.tempoState.active ? "READY" : "ORIGINAL"
            textFormat: Text.PlainText
            color: surface.tempoState.errorCode ? Brand.ConfluxTheme.warning : Brand.ConfluxTheme.muted
            font.family: Brand.ConfluxTheme.displayFont
            font.pixelSize: Brand.ConfluxTheme.textPixels(8)
            Accessible.name: surface.deckName + " tempo " + text
        }
        DeckButton {
            id: resetButton
            focusColor: surface.deckColor
            x: 0
            y: parent.height - 44
            width: 48
            height: 44
            text: "RESET"
            fontPixelSize: 8
            buttonObjectName: "deck" + surface.deckIndex + "TempoReset"
            accessibleName: surface.deckName + " reset tempo"
            available: surface.canResetTempo
            actionDescription: surface.scratchBusy ? surface.scratchHint
                               : "Return to the reference BPM and retain the Master Tempo selection."
            unavailableReason: surface.scratchBusy ? surface.scratchHint
                               : surface.residentHold.active ? "Leave recovery before resetting tempo."
                               : "Reset needs a loaded deck with an active tempo adjustment."
            onPressed: surface.controller.resetTempo(surface.deckIndex)
        }
        MouseArea { id: tempoHover; anchors.fill: parent; hoverEnabled: true; acceptedButtons: Qt.NoButton }
        ToolTip.visible: tempoHover.containsMouse
        ToolTip.delay: 450
        ToolTip.text: surface.scratchBusy ? surface.scratchHint
                      : surface.residentHold.active ? tempoRail.recoveryHint
                      : surface.hasReferenceBpm ? "BPM ±6% · Down: faster · Up: slower · Arrows: 0.1 BPM · Shift: 1 BPM · Reset restores reference BPM."
                      : "Set the track's reference BPM in the display to use the BPM rail."
    }

    Popup {
        id: bpmEditor
        objectName: "deck" + surface.deckIndex + "BpmEditor"
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: 320
        padding: 16
        modal: true
        focus: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
        property string openedSourceId: ""
        readonly property bool sameSource: openedSourceId === surface.sourceId
        readonly property bool canSubmit: opened && surface.canEditBpm && sameSource
        function openForSource() {
            if (!surface.canEditBpm)
                return
            openedSourceId = surface.sourceId
            open()
        }
        onOpened: {
            bpmInput.text = surface.hasReferenceBpm ? surface.referenceBpm.toFixed(1) : ""
            bpmInput.forceActiveFocus()
            bpmInput.selectAll()
        }
        function applyReference() {
            if (!canSubmit || !bpmInput.acceptableInput)
                return
            const bpm = Number(bpmInput.text)
            if (!Number.isFinite(bpm) || bpm < 20 || bpm > 400)
                return
            if (surface.controller.setBpmOverride(surface.deckIndex, bpm))
                close()
        }
        contentItem: Column {
            spacing: 10
            Label { text: surface.deckName + " reference BPM"; font.bold: true }
            Label {
                width: parent.width
                text: "Original-speed BPM. Changing this number does not change the audio or sync decks."
                wrapMode: Text.WordWrap
            }
            Label {
                objectName: "deck" + surface.deckIndex + "BpmEstimate"
                text: Number(surface.bpmState.estimated) > 0 ? "Estimated: " + Number(surface.bpmState.estimated).toFixed(1) + " BPM" : "Estimated: unavailable"
            }
            Label { text: "Manual reference BPM (20–400)" }
            TextField {
                id: bpmInput
                objectName: "deck" + surface.deckIndex + "BpmInput"
                width: parent.width
                height: 44
                selectByMouse: true
                inputMethodHints: Qt.ImhFormattedNumbersOnly
                validator: DoubleValidator { bottom: 20; top: 400; decimals: 1; notation: DoubleValidator.StandardNotation; locale: "C" }
                Accessible.name: surface.deckName + " manual reference BPM"
                onAccepted: bpmEditor.applyReference()
            }
            Row {
                spacing: 8
                Button {
                    objectName: "deck" + surface.deckIndex + "BpmApply"
                    width: (bpmInput.width - 8) / 2
                    height: 44
                    text: "Apply"
                    Accessible.name: text
                    function accessiblePressAction() {
                        if (enabled && !pressed) clicked()
                    }
                    enabled: bpmEditor.canSubmit && bpmInput.acceptableInput
                    onClicked: bpmEditor.applyReference()
                }
                Button {
                    objectName: "deck" + surface.deckIndex + "BpmAutomatic"
                    width: (bpmInput.width - 8) / 2
                    height: 44
                    text: "Use automatic"
                    Accessible.name: text
                    function accessiblePressAction() {
                        if (enabled && !pressed) clicked()
                    }
                    enabled: bpmEditor.canSubmit && Boolean(surface.bpmState.manual)
                    onClicked: {
                        if (!enabled)
                            return
                        if (surface.controller.clearBpmOverride(surface.deckIndex))
                            bpmEditor.close()
                    }
                }
            }
            Label {
                width: parent.width
                text: surface.hasReferenceBpm ? "Using " + (surface.bpmState.manual ? "manual" : "estimated") + " reference: " + surface.referenceBpm.toFixed(1) + " BPM" : "Reference BPM is unknown."
                wrapMode: Text.WordWrap
            }
        }
    }
}

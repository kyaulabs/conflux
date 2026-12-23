// SPDX-License-Identifier: AGPL-3.0-or-later
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../brand/integration/qtquick" as Brand

Rectangle {
    id: root
    function tabOrder() {
        const strips = []
        for (let i = 0; i < channels.count; ++i) {
            const strip = channels.itemAt(i)
            if (strip.audioDeck >= 0)
                strips[strip.audioDeck] = strip
        }
        return { gains: strips.map(strip => strip.gainControl),
                 controls: strips[0].tabOrder().concat(strips[1].tabOrder(),
                              [masterLevelKnob.tabTarget, cueLevelKnob.tabTarget, crossfader]) }
    }
    required property var controller
    implicitWidth: 360
    implicitHeight: 670
    radius: 9
    border.color: Brand.ConfluxTheme.dark ? "#51555D" : "#969A9E"
    border.width: 1
    gradient: Gradient {
        GradientStop { position: 0; color: Brand.ConfluxTheme.dark ? "#34383E" : "#ECECE8" }
        GradientStop { position: 0.12; color: Brand.ConfluxTheme.dark ? "#24272C" : "#D9DAD7" }
        GradientStop { position: 0.85; color: Brand.ConfluxTheme.dark ? "#1D2025" : "#CDCFCD" }
        GradientStop { position: 1; color: Brand.ConfluxTheme.dark ? "#30343B" : "#E5E5E1" }
    }
    readonly property color etched: Brand.ConfluxTheme.dark ? Brand.ConfluxTheme.muted : "#4D535B"
    readonly property real smallKnob: height < 760 ? 27 : 34
    readonly property var routing: controller.audioRouting
    function refreshLevelKnobs() {
        masterLevelKnob.refreshAcknowledgement(Number(controller.masterGain))
        cueLevelKnob.refreshAcknowledgement(Number(controller.cueGain))
    }
    Component.onCompleted: refreshLevelKnobs()
    Connections {
        target: root.controller
        function onStateChanged() { root.refreshLevelKnobs() }
    }

    // Fine horizontal lines suggest a brushed face without a bitmap texture.
    Repeater {
        model: Math.floor(root.height / 5)
        Rectangle {
            required property int index
            x: 2
            y: index * 5 + 2
            width: root.width - 4
            height: 1
            color: Brand.ConfluxTheme.dark ? "#FFFFFF" : "#525860"
            opacity: 0.025
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 11
        spacing: 7

        RowLayout {
            Layout.fillWidth: true
            Layout.preferredHeight: 27
            Text {
                text: "CONFLUX / MIXER"
                color: Brand.ConfluxTheme.text
                font.family: Brand.ConfluxTheme.displayFont
                font.pixelSize: Brand.ConfluxTheme.textPixels(19)
                font.weight: Font.DemiBold
                font.letterSpacing: 1
            }
            Item { Layout.fillWidth: true }
            Text {
                text: "4 CHANNEL"
                color: root.etched
                font.family: Brand.ConfluxTheme.displayFont
                font.pixelSize: Brand.ConfluxTheme.textPixels(11)
            }
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.minimumHeight: 390
            spacing: 5

            Repeater {
                id: channels
                model: [
                    { name: "C", channel: 1, audioDeck: -1 },
                    { name: "A", channel: 2, audioDeck: 0 },
                    { name: "B", channel: 3, audioDeck: 1 },
                    { name: "D", channel: 4, audioDeck: -1 }
                ]
                delegate: Rectangle {
                    id: strip
                    readonly property Item gainControl: levelFader
                    function tabOrder() {
                        const items = []
                        for (let i = 0; i < knobs.count; ++i)
                            items.push(knobs.itemAt(i).tabTarget)
                        return items.concat([headphoneCue])
                    }
                    required property var modelData
                    readonly property int audioDeck: modelData.audioDeck
                    readonly property var deck: audioDeck >= 0 ? root.controller.decks[audioDeck] : null
                    readonly property bool available: audioDeck >= 0 && Boolean(deck.loaded) && root.controller.outputReady && !deck.replacing
                    readonly property color deckColor: audioDeck === 0 ? Brand.ConfluxTheme.deckA
                                                       : audioDeck === 1 ? Brand.ConfluxTheme.deckB : root.etched
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    Layout.minimumWidth: 40
                    color: Brand.ConfluxTheme.dark ? Brand.ConfluxTheme.surface : Brand.ConfluxTheme.raised
                    border.color: Brand.ConfluxTheme.dark ? "#3A3F47" : "#A7ACA9"
                    radius: 3

                    ColumnLayout {
                        anchors.fill: parent
                        anchors.margins: 3
                        spacing: 3

                        Column {
                            Layout.fillWidth: true
                            Layout.preferredHeight: Math.max(34, implicitHeight)
                            Text {
                                width: parent.width
                                horizontalAlignment: Text.AlignHCenter
                                text: strip.modelData.channel + " / " + strip.modelData.name
                                Accessible.name: "Channel " + strip.modelData.channel + ", deck " + strip.modelData.name
                                elide: Text.ElideRight
                                font.family: Brand.ConfluxTheme.displayFont
                                font.pixelSize: Brand.ConfluxTheme.textPixels(14)
                                font.weight: Font.DemiBold
                                color: strip.deckColor
                            }
                            Text {
                                width: parent.width
                                horizontalAlignment: Text.AlignHCenter
                                text: strip.audioDeck < 0 ? "Unused" : "DECK " + strip.modelData.name
                                elide: Text.ElideRight
                                font.family: Brand.ConfluxTheme.displayFont
                                font.pixelSize: Brand.ConfluxTheme.textPixels(9)
                                color: root.etched
                            }
                        }

                        Repeater {
                            id: knobs
                            model: ["TRIM", "HI", "MID", "LOW", "COLOR"]
                            SurfaceKnob {
                                id: eqKnob
                                required property string modelData
                                readonly property int eqBand: modelData === "LOW" ? 0 : modelData === "MID" ? 1 : modelData === "HI" ? 2 : -1
                                readonly property string bandName: modelData === "HI" ? "high" : modelData === "MID" ? "mid" : "low"
                                readonly property real acceptedDb: {
                                    const gains = strip.deck ? strip.deck.eqGainDb : null
                                    const db = gains && eqBand >= 0 ? Number(gains[eqBand]) : 0
                                    return Number.isFinite(db) ? Math.max(-26, Math.min(6, db)) : 0
                                }
                                readonly property string dbText: (acceptedDb > 0 ? "+" : "") + acceptedDb.toFixed(1) + " dB"
                                readonly property string effectText: acceptedDb < 0 ? "cut" : acceptedDb > 0 ? "boost" : "neutral"
                                function normalizedDb(db) {
                                    return db <= 0 ? .5 + db / 52 : .5 + db / 12
                                }
                                Layout.fillWidth: true
                                knobDiameter: root.smallKnob
                                caption: modelData
                                dialObjectName: eqBand >= 0 ? (strip.audioDeck >= 0 ? "deck" + strip.audioDeck : "reserved" + strip.modelData.name) + "Eq" + modelData : ""
                                activeControl: eqBand >= 0 && strip.available
                                acknowledgedValue: normalizedDb(acceptedDb)
                                indicatorColor: strip.deckColor
                                accessibleName: eqBand < 0 ? modelData : (strip.audioDeck >= 0 ? "Deck " : "Reserved channel ") + strip.modelData.name + " " + bandName + " EQ, " + dbText + " " + effectText
                                helpText: modelData === "TRIM" ? "Input trim is not implemented. Use CHANNEL LEVEL."
                                          : modelData === "COLOR" ? "Channel filter and color effects are not implemented."
                                          : strip.audioDeck < 0 ? "Additional decks are not implemented."
                                          : "Deck " + strip.modelData.name + " " + bandName + " EQ accepted target: " + dbText + " " + effectText + ". Cut up to 26 dB or boost up to 6 dB; center is 0 dB."
                                onMoved: function(newValue) {
                                    if (activeControl)
                                        root.controller.setEqGainDb(strip.audioDeck, eqBand, newValue <= .5 ? (newValue - .5) * 52 : (newValue - .5) * 12)
                                }
                                keyboardStep: delta => root.controller.stepEqGain(strip.audioDeck, eqBand, delta)
                                Connections {
                                    target: strip.audioDeck >= 0 && eqKnob.eqBand >= 0 ? root.controller : null
                                    function onStateChanged() { eqKnob.refreshAcknowledgement(eqKnob.normalizedDb(eqKnob.acceptedDb)) }
                                }
                            }
                        }

                        CheckBox {
                            id: headphoneCue
                            objectName: strip.audioDeck >= 0 ? "deck" + strip.audioDeck + "CueSelect" : "reserved" + strip.modelData.name + "CueSelect"
                            Layout.fillWidth: true
                            Layout.preferredHeight: 25
                            text: "CUE"
                            indicator: null
                            checked: strip.audioDeck >= 0 && Boolean(strip.deck.cueSelected)
                            // Only a controller snapshot changes the checked state.
                            nextCheckState: function() { return checkState }
                            enabled: strip.available
                            focusPolicy: Qt.StrongFocus
                            function requestSelection() {
                                if (enabled)
                                    root.controller.toggleCueSelected(strip.audioDeck)
                            }
                            property int heldCueKey: 0
                            property bool nativePressOwned: false
                            onPressed: nativePressOwned = heldCueKey === 0
                            onCanceled: nativePressOwned = false
                            onClicked: {
                                // A native press that overlapped a key stays unowned through release.
                                const ownsGesture = nativePressOwned
                                nativePressOwned = false
                                if (ownsGesture)
                                    requestSelection()
                            }
                            function isCueActivationKey(key) {
                                return key === Qt.Key_Return || key === Qt.Key_Enter || key === Qt.Key_Space
                            }
                            // A key activates cue only when that same key is released.
                            Keys.priority: Keys.BeforeItem
                            Keys.onPressed: event => {
                                if (!isCueActivationKey(event.key))
                                    return
                                event.accepted = true
                                if (!event.isAutoRepeat && !pressed && heldCueKey === 0)
                                    heldCueKey = event.key
                            }
                            Keys.onReleased: event => {
                                if (!isCueActivationKey(event.key))
                                    return
                                event.accepted = true
                                if (!event.isAutoRepeat && heldCueKey === event.key) {
                                    heldCueKey = 0
                                    requestSelection()
                                }
                            }
                            onActiveFocusChanged: { if (!activeFocus) heldCueKey = 0 }
                            onEnabledChanged: {
                                if (!enabled) {
                                    heldCueKey = 0
                                    nativePressOwned = false
                                }
                            }
                            Accessible.checkable: true
                            Accessible.name: "Deck " + strip.modelData.name + " headphone cue"
                            Accessible.description: strip.audioDeck < 0 ? qsTr("Additional decks are not implemented.")
                                : qsTr("Select this deck for pre-fader headphones.") + " " + root.routing.cueDescription
                            // Route the built-in actions through the acknowledged selection.
                            function accessiblePressAction() {
                                if (!pressed && heldCueKey === 0)
                                    requestSelection()
                            }
                            function accessibleToggleAction() { accessiblePressAction() }
                            contentItem: Text {
                                text: headphoneCue.text
                                horizontalAlignment: Text.AlignHCenter
                                verticalAlignment: Text.AlignVCenter
                                color: headphoneCue.checked ? Brand.ConfluxTheme.primaryText : root.etched
                                font.family: Brand.ConfluxTheme.displayFont
                                font.pixelSize: Brand.ConfluxTheme.textPixels(12)
                                font.weight: Font.DemiBold
                            }
                            background: Rectangle {
                                radius: 3
                                color: headphoneCue.checked ? Brand.ConfluxTheme.primary
                                                      : Brand.ConfluxTheme.dark ? "#292D33" : "#CACDCB"
                                border.color: headphoneCue.activeFocus ? Brand.ConfluxTheme.primary : Brand.ConfluxTheme.controlBorder
                            }
                            ToolTip.visible: hovered || activeFocus
                            ToolTip.text: headphoneCue.Accessible.description
                        }

                        Text {
                            Layout.fillWidth: true
                            text: "LEVEL"
                            horizontalAlignment: Text.AlignHCenter
                            color: Brand.ConfluxTheme.text
                            font.family: Brand.ConfluxTheme.displayFont
                            font.pixelSize: Brand.ConfluxTheme.textPixels(11)
                            font.weight: Font.DemiBold
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            Layout.minimumHeight: 100
                            spacing: 2
                            Slider {
                                id: levelFader
                                objectName: strip.audioDeck >= 0 ? "deck" + strip.audioDeck + "Gain" : "reserved" + strip.modelData.name + "Gain"
                                Layout.fillWidth: true
                                Layout.fillHeight: true
                                Layout.minimumHeight: 100
                                orientation: Qt.Vertical
                                from: 0
                                to: 1
                                readonly property real minimumValue: Math.min(from, to)
                                readonly property real maximumValue: Math.max(from, to)
                                stepSize: 0.01
                                enabled: strip.available
                                focusPolicy: Qt.StrongFocus
                                leftPadding: 3
                                rightPadding: 3
                                topPadding: 8
                                bottomPadding: 8
                                Accessible.name: "Deck " + strip.modelData.name + " gain"
                                Accessible.description: strip.audioDeck < 0 ? "Additional decks are not implemented."
                                                           : "Linear channel level, zero to one hundred percent."
                                function accessibleIncreaseAction() { requestStep(stepSize) }
                                function accessibleDecreaseAction() { requestStep(-stepSize) }
                                function requestStep(delta) {
                                    if (enabled)
                                        root.controller.setDeckGain(strip.audioDeck, delta, true)
                                }
                                Keys.onPressed: event => {
                                    if (event.key !== Qt.Key_Up && event.key !== Qt.Key_Down)
                                        return
                                    requestStep(event.key === Qt.Key_Up ? stepSize : -stepSize)
                                    event.accepted = true
                                }
                                Keys.onReleased: event => {
                                    if (event.key === Qt.Key_Up || event.key === Qt.Key_Down)
                                        event.accepted = true
                                }
                                property bool initialized: false
                                property bool restoringAcknowledgement: false
                                property real acknowledgedValue: 0
                                function refreshAcknowledgement() {
                                    if (!initialized)
                                        return
                                    const current = strip.audioDeck >= 0 ? root.controller.decks[strip.audioDeck] : null
                                    const next = current ? Number(current.gain) : 0
                                    if (!Number.isFinite(next))
                                        return
                                    const previousGuard = restoringAcknowledgement
                                    restoringAcknowledgement = true
                                    acknowledgedValue = Math.max(from, Math.min(to, next))
                                    if (!pressed)
                                        value = acknowledgedValue
                                    restoringAcknowledgement = previousGuard
                                }
                                function restoreAccepted() {
                                    if (!initialized || pressed)
                                        return
                                    const previousGuard = restoringAcknowledgement
                                    restoringAcknowledgement = true
                                    value = acknowledgedValue
                                    restoringAcknowledgement = previousGuard
                                }
                                function requestValue(candidate) {
                                    const current = strip.audioDeck >= 0 ? root.controller.decks[strip.audioDeck] : null
                                    if (initialized && current && current.loaded && !current.replacing &&
                                            root.controller.outputReady && Number.isFinite(candidate))
                                        root.controller.setDeckGain(strip.audioDeck, Math.max(from, Math.min(to, candidate)))
                                }
                                onValueChanged: {
                                    if (!initialized || restoringAcknowledgement)
                                        return
                                    if (!Number.isFinite(value)) {
                                        restoreAccepted()
                                    } else if (pressed) {
                                        requestValue(value)
                                    } else if (value !== acknowledgedValue) {
                                        const candidate = value
                                        const previousGuard = restoringAcknowledgement
                                        restoringAcknowledgement = true
                                        requestValue(candidate)
                                        value = acknowledgedValue
                                        restoringAcknowledgement = previousGuard
                                    }
                                }
                                onPressedChanged: { if (!pressed) restoreAccepted() }
                                Component.onCompleted: { initialized = true; refreshAcknowledgement() }
                                Connections {
                                    target: root.controller
                                    function onStateChanged() { levelFader.refreshAcknowledgement() }
                                }
                                ToolTip.visible: hovered || activeFocus
                                ToolTip.text: strip.audioDeck < 0 ? "Additional decks are not implemented."
                                             : !strip.deck.loaded ? "Load Deck " + strip.modelData.name + " to change its level."
                                             : "Channel level " + Math.round(value * 100) + "%"

                                background: Item {
                                    x: levelFader.leftPadding
                                    y: levelFader.topPadding
                                    width: levelFader.availableWidth
                                    height: levelFader.availableHeight
                                    Repeater {
                                        model: 9
                                        Rectangle {
                                            required property int index
                                            x: index % 2 === 0 ? 1 : 5
                                            y: index * (parent.height - 1) / 8
                                            width: parent.width - x * 2
                                            height: 1
                                            color: root.etched
                                            opacity: 0.65
                                        }
                                    }
                                    Rectangle {
                                        anchors.horizontalCenter: parent.horizontalCenter
                                        width: 8
                                        height: parent.height
                                        radius: 4
                                        color: Brand.ConfluxTheme.dark ? "#080A0D" : "#777E83"
                                        border.color: Brand.ConfluxTheme.dark ? "#424954" : "#F2F2ED"
                                        Rectangle {
                                            anchors.horizontalCenter: parent.horizontalCenter
                                            width: 2
                                            height: parent.height - 4
                                            y: 2
                                            color: "#050608"
                                        }
                                    }
                                }
                                handle: Rectangle {
                                    x: levelFader.leftPadding + (levelFader.availableWidth - width) / 2
                                    y: levelFader.topPadding + levelFader.visualPosition * (levelFader.availableHeight - height)
                                    width: Math.min(36, levelFader.availableWidth)
                                    height: 25
                                    radius: 3
                                    opacity: strip.available ? 1 : 0.5
                                    border.width: levelFader.activeFocus ? 2 : 1
                                    border.color: levelFader.activeFocus ? Brand.ConfluxTheme.primary : "#777E86"
                                    gradient: Gradient {
                                        GradientStop { position: 0; color: "#E3E5E2" }
                                        GradientStop { position: 0.4; color: "#8D9398" }
                                        GradientStop { position: 0.48; color: "#C9CDCD" }
                                        GradientStop { position: 1; color: "#555D65" }
                                    }
                                    Rectangle {
                                        anchors.centerIn: parent
                                        width: parent.width - 5
                                        height: 2
                                        color: "#15191E"
                                    }
                                }
                            }
                            StereoMeter {
                                objectName: strip.audioDeck >= 0 ? "deck" + strip.audioDeck + "Meter" : "reserved" + strip.modelData.name + "Meter"
                                Layout.preferredWidth: 17
                                Layout.fillHeight: true
                                meter: strip.audioDeck >= 0 ? strip.deck.meter : ({})
                                active: strip.available
                                caption: "Deck " + strip.modelData.name + " pre-fader peak and RMS"
                            }
                        }

                        Text {
                            Layout.fillWidth: true
                            Layout.preferredHeight: 17
                            text: strip.audioDeck < 0 ? "UNAVAILABLE" : Math.round(strip.deck.gain * 100) + "%"
                            horizontalAlignment: Text.AlignHCenter
                            color: strip.audioDeck < 0 ? root.etched : strip.deckColor
                            font.family: Brand.ConfluxTheme.displayFont
                            font.pixelSize: Brand.ConfluxTheme.textPixels(strip.audioDeck < 0 ? 9 : 14)
                        }
                    }
                }
            }

            ColumnLayout {
                Layout.preferredWidth: 65
                Layout.fillHeight: true
                spacing: 9
                SurfaceKnob {
                    id: masterLevelKnob
                    Layout.fillWidth: true
                    knobDiameter: 46
                    caption: "MASTER LEVEL"
                    captionColor: root.etched
                    dialObjectName: "masterGain"
                    activeControl: root.controller.outputReady
                    acknowledgedValue: root.controller.masterGain
                    indicatorColor: Brand.ConfluxTheme.primary
                    helpText: "Linear master level, zero to one hundred percent."
                    onMoved: function(newValue) { root.controller.setMasterGain(newValue) }
                    keyboardStep: delta => root.controller.setMasterGain(delta, true)
                }
                Text {
                    Layout.fillWidth: true
                    text: Math.round(root.controller.masterGain * 100) + "%"
                    horizontalAlignment: Text.AlignHCenter
                    color: Brand.ConfluxTheme.text
                    font.family: Brand.ConfluxTheme.monoFont
                    font.pixelSize: Brand.ConfluxTheme.textPixels(13)
                }
                Text {
                    Layout.fillWidth: true
                    text: "MASTER"
                    horizontalAlignment: Text.AlignHCenter
                    font.family: Brand.ConfluxTheme.displayFont
                    font.pixelSize: Brand.ConfluxTheme.textPixels(11)
                    color: root.etched
                }
                StereoMeter {
                    objectName: "masterMeter"
                    Layout.alignment: Qt.AlignHCenter
                    Layout.preferredWidth: 36
                    Layout.preferredHeight: 70
                    meter: root.controller.meters.master
                    active: root.controller.outputReady
                    caption: "Post-gain master peak and RMS"
                }
                SurfaceKnob {
                    id: cueLevelKnob
                    Layout.fillWidth: true
                    knobDiameter: 34
                    caption: "CUE LEVEL"
                    captionColor: root.etched
                    dialObjectName: "cueGain"
                    activeControl: root.controller.outputReady
                    acknowledgedValue: root.controller.cueGain
                    indicatorColor: Brand.ConfluxTheme.primary
                    helpText: "Separate headphone level " + Math.round(root.controller.cueGain * 100) + "%. No cue audio is sent to the master output."
                    onMoved: function(newValue) { root.controller.setCueGain(newValue) }
                    keyboardStep: delta => root.controller.setCueGain(delta, true)
                }
                StereoMeter {
                    objectName: "cueMeter"
                    Layout.alignment: Qt.AlignHCenter
                    Layout.preferredWidth: 36
                    Layout.preferredHeight: 70
                    meter: root.controller.meters.cue
                    active: root.routing.cueReady
                    caption: "Post-gain headphone cue peak and RMS"
                }
                Text {
                    Layout.fillWidth: true
                    objectName: "cueRouteFeedback"
                    text: root.routing.cueLabel
                    Accessible.name: text
                    Accessible.description: root.routing.cueDescription
                    horizontalAlignment: Text.AlignHCenter
                    wrapMode: Text.WordWrap
                    font.family: Brand.ConfluxTheme.displayFont
                    font.pixelSize: Brand.ConfluxTheme.textPixels(11)
                    color: !root.routing.cueReady ? root.etched
                         : Brand.ConfluxTheme.dark ? Brand.ConfluxTheme.success
                         : Qt.darker(Brand.ConfluxTheme.success, 1.4)
                }
                Item { Layout.fillHeight: true }
                Text {
                    Layout.fillWidth: true
                    text: "BEAT FX\nINACTIVE"
                    horizontalAlignment: Text.AlignHCenter
                    font.family: Brand.ConfluxTheme.displayFont
                    font.pixelSize: Brand.ConfluxTheme.textPixels(11)
                    color: root.etched
                }
            }
        }

        Slider {
            id: crossfader
            objectName: "crossfader"
            Layout.fillWidth: true
            Layout.preferredHeight: 54
            from: 0
            to: 1
            readonly property real minimumValue: Math.min(from, to)
            readonly property real maximumValue: Math.max(from, to)
            stepSize: 0.01
            live: true
            leftPadding: 21
            rightPadding: 21
            topPadding: 24
            bottomPadding: 11
            enabled: root.controller.outputReady
            focusPolicy: Qt.StrongFocus
            Accessible.name: "Crossfader A to B"
            Accessible.description: "Left plays Deck A only; right plays Deck B only. Center keeps both channel levels unchanged. Headphone cue is independent."
            function accessibleIncreaseAction() { requestStep(stepSize) }
            function accessibleDecreaseAction() { requestStep(-stepSize) }
            function requestStep(delta) {
                if (enabled)
                    root.controller.stepCrossfader(delta)
            }
            Keys.onPressed: event => {
                if (event.key !== Qt.Key_Left && event.key !== Qt.Key_Right)
                    return
                const increase = (event.key === Qt.Key_Right) !== mirrored
                requestStep(increase ? stepSize : -stepSize)
                event.accepted = true
            }
            Keys.onReleased: event => {
                if (event.key === Qt.Key_Left || event.key === Qt.Key_Right)
                    event.accepted = true
            }
            property bool initialized: false
            property bool restoringAcknowledgement: false
            property real acknowledgedValue: 0.5
            function refreshAcknowledgement() {
                if (!initialized)
                    return
                const next = Number(root.controller.crossfader)
                if (!Number.isFinite(next))
                    return
                const previousGuard = restoringAcknowledgement
                restoringAcknowledgement = true
                acknowledgedValue = Math.max(from, Math.min(to, next))
                if (!pressed)
                    value = acknowledgedValue
                restoringAcknowledgement = previousGuard
            }
            function restoreAccepted() {
                if (!initialized || pressed)
                    return
                const previousGuard = restoringAcknowledgement
                restoringAcknowledgement = true
                value = acknowledgedValue
                restoringAcknowledgement = previousGuard
            }
            function requestValue(candidate) {
                if (initialized && root.controller.outputReady && Number.isFinite(candidate))
                    root.controller.setCrossfader(Math.max(from, Math.min(to, candidate)))
            }
            onValueChanged: {
                if (!initialized || restoringAcknowledgement)
                    return
                if (!Number.isFinite(value)) {
                    restoreAccepted()
                } else if (pressed) {
                    requestValue(value)
                } else if (value !== acknowledgedValue) {
                    const candidate = value
                    const previousGuard = restoringAcknowledgement
                    restoringAcknowledgement = true
                    requestValue(candidate)
                    value = acknowledgedValue
                    restoringAcknowledgement = previousGuard
                }
            }
            onPressedChanged: { if (!pressed) restoreAccepted() }
            Component.onCompleted: { initialized = true; refreshAcknowledgement() }
            Connections {
                target: root.controller
                function onStateChanged() { crossfader.refreshAcknowledgement() }
            }
            background: Rectangle {
                width: crossfader.width
                height: crossfader.height
                color: Brand.ConfluxTheme.dark ? "#171A1F" : "#D8DAD7"
                border.color: crossfader.activeFocus ? Brand.ConfluxTheme.primary
                                                     : Brand.ConfluxTheme.dark ? "#414750" : "#A7ACA9"
                border.width: crossfader.activeFocus ? 2 : 1
                radius: 3
                Text {
                    anchors.top: parent.top
                    anchors.topMargin: 4
                    anchors.horizontalCenter: parent.horizontalCenter
                    text: "A  /  CROSSFADER  /  B"
                    color: crossfader.enabled ? Brand.ConfluxTheme.text : root.etched
                    font.family: Brand.ConfluxTheme.displayFont
                    font.pixelSize: Brand.ConfluxTheme.textPixels(10)
                }
                Rectangle {
                    x: crossfader.leftPadding
                    y: 31
                    width: crossfader.availableWidth
                    height: 6
                    radius: 3
                    color: Brand.ConfluxTheme.dark ? "#05070A" : "#767E84"
                    border.color: Brand.ConfluxTheme.controlBorder
                }
                Rectangle {
                    anchors.horizontalCenter: parent.horizontalCenter
                    y: 26
                    width: 1
                    height: 16
                    color: root.etched
                }
            }
            handle: Rectangle {
                x: crossfader.leftPadding + crossfader.visualPosition * (crossfader.availableWidth - width)
                y: crossfader.topPadding + (crossfader.availableHeight - height) / 2
                width: 22
                height: 19
                radius: 2
                opacity: crossfader.enabled ? 1 : .5
                color: Brand.ConfluxTheme.dark ? "#5C636B" : "#A4ABA9"
                border.color: crossfader.activeFocus ? Brand.ConfluxTheme.primary : Brand.ConfluxTheme.controlBorder
                Rectangle { anchors.centerIn: parent; width: 2; height: 15; color: "#1B2025" }
            }
            ToolTip.visible: hovered || activeFocus
            ToolTip.text: !enabled ? "Audio output must be ready to use the crossfader."
                                  : "Position " + Math.round(value * 100) + "%: A at left, both at center, B at right. Channel levels and headphone cue stay independent."
        }

        Text {
            Layout.fillWidth: true
            Layout.preferredHeight: Math.max(24, implicitHeight)
            text: "A / B LEVEL · EQ · HEADPHONE CUE · METERS\nTRIM · FILTER · FX INACTIVE"
            wrapMode: Text.WordWrap
            horizontalAlignment: Text.AlignHCenter
            color: root.etched
            font.family: Brand.ConfluxTheme.displayFont
            font.pixelSize: Brand.ConfluxTheme.textPixels(10)
            lineHeight: 1.1
        }
    }
}

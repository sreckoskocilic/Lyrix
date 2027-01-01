import QtQuick

Item {
    id: picker

    property string artist: ""
    property var albums: []
    property var chosen: ({})
    property string tab: "album"
    readonly property var shown: ofType(tab)
    readonly property int longest: Math.max(ofType("album").length, ofType("ep").length)
    readonly property int chosenCount: Object.keys(chosen).length

    signal accepted(string artist, var albums)
    signal closed

    anchors.fill: parent
    visible: false
    z: 90

    function ofType(type) {
        return picker.albums.filter(album => album.type === type);
    }

    function open(name, list) {
        picker.artist = name;
        picker.albums = list;
        picker.chosen = {};
        picker.tab = picker.ofType("album").length > 0 ? "album" : "ep";
        picker.visible = true;
        albumList.positionViewAtBeginning();
        albumList.forceActiveFocus();
    }

    function close() {
        picker.visible = false;
        picker.closed();
    }

    function accept() {
        if (picker.chosenCount === 0)
            return;
        var selected = picker.albums.filter(album => picker.chosen[album.id] === true);
        picker.close();
        picker.accepted(picker.artist, selected);
    }

    function toggle(id) {
        var next = Object.assign({}, picker.chosen);
        if (next[id])
            delete next[id];
        else
            next[id] = true;
        picker.chosen = next;
    }

    function selectAll() {
        var next = Object.assign({}, picker.chosen);
        picker.shown.forEach(album => next[album.id] = true);
        picker.chosen = next;
    }

    function selectNone() {
        var next = Object.assign({}, picker.chosen);
        picker.shown.forEach(album => delete next[album.id]);
        picker.chosen = next;
    }

    Rectangle {
        anchors.fill: parent
        color: Theme.sunk
        opacity: 0.7
    }

    MouseArea {
        anchors.fill: parent
        acceptedButtons: Qt.AllButtons
        hoverEnabled: true
        onWheel: wheel => wheel.accepted = true
    }

    Rectangle {
        anchors.centerIn: parent
        width: Math.min(520, picker.width - 40)
        height: Math.min(header.height + tabs.height + footer.height + 2 + picker.longest * Metrics.rowHeight, picker.height - 40)
        color: Theme.panel
        border.width: 1
        border.color: Theme.line_strong

        Item {
            id: header

            anchors.top: parent.top
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.margins: 1
            height: 38

            Text {
                anchors.left: parent.left
                anchors.leftMargin: 11
                anchors.right: count.left
                anchors.rightMargin: 10
                anchors.verticalCenter: parent.verticalCenter
                elide: Text.ElideRight
                text: picker.artist
                color: Theme.artist
                font.family: FontFamily
                font.pixelSize: Metrics.ui
                font.bold: true
            }

            Text {
                id: count

                anchors.right: parent.right
                anchors.rightMargin: 11
                anchors.verticalCenter: parent.verticalCenter
                text: picker.chosenCount + " selected"
                color: Theme.dim
                font.family: FontFamily
                font.pixelSize: Metrics.ui - 2
            }

            Rectangle {
                anchors.bottom: parent.bottom
                width: parent.width
                height: 1
                color: Theme.line
            }
        }

        Row {
            id: tabs

            anchors.top: header.bottom
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.leftMargin: 1
            anchors.rightMargin: 1
            height: 28

            Repeater {
                model: [
                    {
                        "type": "album",
                        "label": "Albums"
                    },
                    {
                        "type": "ep",
                        "label": "EPs"
                    }
                ]

                Rectangle {
                    id: tabButton

                    required property var modelData
                    readonly property bool current: picker.tab === modelData.type

                    width: tabs.width / 2
                    height: tabs.height
                    color: current ? Theme.panel : Theme.sunk

                    Text {
                        anchors.centerIn: parent
                        text: tabButton.modelData.label + " (" + picker.ofType(tabButton.modelData.type).length + ")"
                        color: tabButton.current ? Theme.accent : Theme.dim
                        font.family: FontFamily
                        font.pixelSize: Metrics.ui - 2
                    }

                    Rectangle {
                        anchors.bottom: parent.bottom
                        width: parent.width
                        height: tabButton.current ? 2 : 1
                        color: tabButton.current ? Theme.accent : Theme.line
                    }

                    HoverHandler {
                        cursorShape: Qt.PointingHandCursor
                    }

                    TapHandler {
                        onTapped: {
                            picker.tab = tabButton.modelData.type;
                            albumList.positionViewAtBeginning();
                        }
                    }
                }
            }
        }

        ListView {
            id: albumList

            anchors.top: tabs.bottom
            anchors.bottom: footer.top
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.leftMargin: 1
            anchors.rightMargin: 1
            clip: true
            boundsBehavior: Flickable.StopAtBounds
            model: picker.shown

            Keys.onReturnPressed: picker.accept()
            Keys.onEnterPressed: picker.accept()

            delegate: Rectangle {
                id: row

                required property var modelData
                readonly property bool checked: picker.chosen[modelData.id] === true

                width: albumList.width
                height: Metrics.rowHeight
                color: checked ? Theme.select : (hover.hovered ? Theme.sunk : "transparent")

                HoverHandler {
                    id: hover
                }

                MouseArea {
                    anchors.fill: parent
                    onClicked: picker.toggle(row.modelData.id)
                }

                Rectangle {
                    id: box

                    anchors.left: parent.left
                    anchors.leftMargin: 11
                    anchors.verticalCenter: parent.verticalCenter
                    width: 13
                    height: 13
                    color: Theme.sunk
                    border.width: 1
                    border.color: row.checked ? Theme.accent : Theme.line_strong

                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: 3
                        visible: row.checked
                        color: Theme.accent
                    }
                }

                Text {
                    anchors.left: box.right
                    anchors.leftMargin: 9
                    anchors.right: meta.left
                    anchors.rightMargin: 9
                    anchors.verticalCenter: parent.verticalCenter
                    elide: Text.ElideRight
                    textFormat: Text.PlainText
                    text: row.modelData.name
                    color: Theme.album
                    font.family: FontFamily
                    font.pixelSize: Metrics.ui - 1
                }

                Text {
                    id: meta

                    anchors.right: parent.right
                    anchors.rightMargin: 11
                    anchors.verticalCenter: parent.verticalCenter
                    text: (row.modelData.stored ? "in catalog  " : "") + (row.modelData.year || "    ")
                    textFormat: Text.PlainText
                    color: Theme.faint
                    font.family: FontFamily
                    font.pixelSize: Metrics.ui - 3
                }
            }
        }

        Item {
            id: footer

            anchors.bottom: parent.bottom
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.margins: 1
            height: 40

            Rectangle {
                width: parent.width
                height: 1
                color: Theme.line
            }

            Row {
                anchors.left: parent.left
                anchors.leftMargin: 8
                anchors.verticalCenter: parent.verticalCenter
                spacing: 4

                FlatButton {
                    label: "Select all"
                    onActivated: picker.selectAll()
                }

                FlatButton {
                    label: "Select none"
                    onActivated: picker.selectNone()
                }
            }

            Row {
                anchors.right: parent.right
                anchors.rightMargin: 8
                anchors.verticalCenter: parent.verticalCenter
                spacing: 4

                FlatButton {
                    label: "Cancel"
                    onActivated: picker.close()
                }

                FlatButton {
                    label: "Import"
                    primary: true
                    enabled: picker.chosenCount > 0
                    onActivated: picker.accept()
                }
            }
        }
    }
}

import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Panel {
  id: root
  moduleName: "manyeeter.tasks"
  ipcTarget: "manyeeter.tasks"
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  readonly property color foreground: bar ? bar.foreground : Commons.Color.foreground
  readonly property color urgent: bar ? bar.urgent : Commons.Color.urgent
  readonly property color dim: Qt.darker(foreground, 1.55)
  readonly property color accent: Commons.Color.accent
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family

  readonly property string pluginDir: decodeURIComponent(String(Qt.resolvedUrl(".")).replace(/^file:\/\//, "").replace(/\/$/, ""))
  readonly property string ctlPath: pluginDir + "/tasksd.py"
  readonly property string statePath: {
    var xdg = Quickshell.env("XDG_STATE_HOME")
    var home = Quickshell.env("HOME")
    var base = (xdg && String(xdg) !== "") ? String(xdg) : String(home) + "/.local/state"
    return base + "/omarchy/tasks/tasks.json"
  }

  property var tasks: []
  property string lastTasksJson: ""
  property string activeTab: "all"
  property string newTitle: ""
  property string newPriority: "medium"
  property string editingId: ""
  property string editTitle: ""
  property string editNotes: ""
  property string editWorkdir: ""
  property string editPriority: "medium"
  property string priorityMenuTaskId: ""
  property int priorityMenuIndex: 0
  readonly property bool priorityMenuOpen: !!(panel.loadedContent && panel.loadedContent.priorityPopup && panel.loadedContent.priorityPopup.opened)
  readonly property var priorityOptions: [
    { key: "low", label: strings.t("priorityLow") },
    { key: "medium", label: strings.t("priorityMedium") },
    { key: "high", label: strings.t("priorityHigh") }
  ]
  property string message: ""
  property var ctlQueue: []

  readonly property var orderedTasks: {
    var rank = { high: 2, medium: 1, low: 0 }
    var statusRank = { running: 0, failed: 1, queued: 2, done: 3, split: 3 }
    var list = (root.tasks || []).slice()
    list.sort(function(a, b) {
      var p = (rank[b.priority] || 0) - (rank[a.priority] || 0)
      if (p !== 0) return p
      var s = (statusRank[a.status] !== undefined ? statusRank[a.status] : 4)
            - (statusRank[b.status] !== undefined ? statusRank[b.status] : 4)
      if (s !== 0) return s
      var o = Number(a.order || 0) - Number(b.order || 0)
      if (o !== 0) return o
      return String(a.id).localeCompare(String(b.id))
    })
    return list
  }
  readonly property var openTasks: orderedTasks.filter(function(t) {
    return t.status === "queued" || t.status === "running"
  })
  readonly property int openCount: openTasks.length
  readonly property bool hasHigh: tasks.some(function(t) {
    return t.priority === "high" && (t.status === "queued" || t.status === "running")
  })
  readonly property int doneCount: tasks.filter(function(t) { return t.status === "done" }).length
  readonly property int completedCount: tasks.filter(function(t) { return root.isCompletedTask(t) }).length

  function isCompletedTask(task) {
    return !!task && (task.status === "done" || task.status === "split")
  }

  function taskMatchesTab(task, tab) {
    if (!task) return false
    if (tab === "pending") return task.status === "queued"
    if (tab === "running") return task.status === "running"
    if (tab === "completed") return root.isCompletedTask(task)
    return true
  }

  readonly property var filteredTasks: orderedTasks.filter(function(t) {
    return root.taskMatchesTab(t, root.activeTab)
  })

  function emptyTabText() {
    if (root.activeTab === "pending") return strings.t("emptyPending")
    if (root.activeTab === "running") return strings.t("emptyRunning")
    if (root.activeTab === "completed") return strings.t("emptyCompleted")
    return strings.t("empty")
  }

  function parseTasks(text) {
    var raw = String(text || "{}")
    if (raw === root.lastTasksJson) return
    try {
      var data = JSON.parse(raw)
      root.tasks = (data && Array.isArray(data.tasks)) ? data.tasks : []
      root.lastTasksJson = raw
    } catch (e) {
      // Keep the last good list while the file is mid-write.
    }
  }

  function runCtl(args) {
    root.ctlQueue = root.ctlQueue.concat([args])
    root.pumpCtl()
  }

  function pumpCtl() {
    if (ctl.running || root.ctlQueue.length === 0) return
    var next = root.ctlQueue[0]
    root.ctlQueue = root.ctlQueue.slice(1)
    ctl.command = ["python3", root.ctlPath].concat(next)
    ctl.running = true
  }

  function ensureDaemon() {
    if (!daemonProc.running) daemonProc.running = true
  }

  function addTask() {
    var title = root.newTitle.trim()
    if (title === "") return
    root.runCtl(["add", "--priority=" + root.newPriority, "--", title])
    root.newTitle = ""
    var field = panel.loadedContent ? panel.loadedContent.newField : null
    if (field) field.clear()
    root.message = ""
  }

  function startEdit(task) {
    root.editTitle = task.title || ""
    root.editNotes = task.notes || ""
    root.editWorkdir = task.workdir || ""
    root.editPriority = task.priority || "medium"
    root.editingId = task.id
  }

  function cancelEdit() {
    root.editingId = ""
  }

  function saveEdit() {
    if (root.editingId === "") return
    if (root.editTitle.trim() === "") return
    root.runCtl([
      "edit", root.editingId,
      "--title=" + root.editTitle.trim(),
      "--notes=" + root.editNotes.trim(),
      "--workdir=" + root.editWorkdir.trim(),
      "--priority=" + root.editPriority
    ])
    root.editingId = ""
  }

  function priorityIndexFor(p) {
    for (var i = 0; i < root.priorityOptions.length; i++) {
      if (root.priorityOptions[i].key === p) return i
    }
    return 1
  }

  function setPriority(taskId, priority) {
    if (!taskId || !priority) return
    if (root.editingId === taskId) root.editPriority = priority
    for (var i = 0; i < root.tasks.length; i++) {
      if (root.tasks[i].id === taskId && root.tasks[i].priority === priority) return
    }
    root.runCtl(["priority", taskId, priority])
  }

  function openPriorityMenu(task, anchor) {
    var container = panel.loadedContent
    var popup = container ? container.priorityPopup : null
    if (!task || !anchor || !container || !popup) return
    root.priorityMenuTaskId = task.id || ""
    root.priorityMenuIndex = root.priorityIndexFor(task.priority || "medium")
    var pos = anchor.mapToItem(container, 0, anchor.height)
    var gap = Style.space(4)
    var popupH = root.priorityOptions.length * Style.spacing.popupRowHeight + popup.padding * 2
    var desiredX = container.LayoutMirroring.enabled ? (pos.x + anchor.width - popup.width) : pos.x
    var x = Math.max(0, Math.min(container.width - popup.width, desiredX))
    var y = pos.y + gap
    if (y + popupH > container.height && pos.y - anchor.height - gap - popupH >= 0) {
      y = pos.y - anchor.height - gap - popupH
    }
    popup.x = Math.round(x)
    popup.y = Math.round(y)
    popup.open()
  }

  function deleteTask(task) {
    if (root.editingId === task.id) root.editingId = ""
    root.runCtl(["delete", task.id])
  }

  function clearCompleted() {
    if (root.completedCount === 0) return
    if (root.editingId !== "") {
      for (var i = 0; i < root.tasks.length; i++) {
        if (root.tasks[i].id === root.editingId && root.isCompletedTask(root.tasks[i])) {
          root.editingId = ""
          break
        }
      }
    }
    if (panel.loadedContent && panel.loadedContent.priorityPopup) {
      panel.loadedContent.priorityPopup.close()
    }
    root.runCtl(["clear-completed"])
  }

  function priorityLabel(p) {
    return p === "high" ? strings.t("priorityHigh") : (p === "low" ? strings.t("priorityLow") : strings.t("priorityMedium"))
  }

  function priorityColor(p) {
    return p === "high" ? root.urgent : (p === "low" ? root.dim : root.accent)
  }

  function statusLabel(t) {
    if (t.status === "running") return strings.t("statusRunning").arg(t.assignee || "?")
    if (t.status === "done") return strings.t("statusDone")
    if (t.status === "split") return strings.t("statusSplit")
    if (t.status === "failed") return strings.t("statusFailed")
    return t.assignee ? strings.t("statusQueuedFor").arg(t.assignee) : strings.t("statusQueued")
  }

  FileView {
    id: tasksFile
    path: root.statePath
    watchChanges: true
    printErrors: false
    onLoaded: root.parseTasks(text())
    onFileChanged: reload()
    onLoadFailed: {
      root.tasks = []
      root.lastTasksJson = ""
    }
  }

  // Atomic renames replace the watched inode; poll as a safety net.
  Timer {
    interval: 2000
    repeat: true
    running: true
    onTriggered: if (!tasksFile.loading) tasksFile.reload()
  }

  Process {
    id: ctl
    onExited: {
      tasksFile.reload()
      root.pumpCtl()
    }
  }

  Process {
    id: daemonProc
    command: ["python3", root.ctlPath, "ensure-daemon"]
  }

  Component.onCompleted: {
    root.ensureDaemon()
    tasksFile.reload()
  }

  onOpenedChanged: {
    if (opened) {
      root.ensureDaemon()
      tasksFile.reload()
    } else if (panel.loadedContent && panel.loadedContent.priorityPopup) {
      panel.loadedContent.priorityPopup.close()
    }
  }

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.openCount > 0 ? "\u{F0132} " + root.openCount : "\u{F0132}"
    active: root.hasHigh
    onPressed: function(buttonCode) {
      if (buttonCode === Qt.RightButton) root.ensureDaemon()
      else root.toggle()
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    contentWidth: panel.fittedContentWidth(Style.space(400))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight, Style.space(720))

    content: Item {
      id: contentRoot
      property alias priorityPopup: priorityPopup
      property alias newField: newField
      implicitHeight: column.implicitHeight
      anchors.fill: parent

      Flickable {
        id: flick
        anchors.fill: parent
        contentWidth: width
        contentHeight: column.implicitHeight
        boundsBehavior: Flickable.StopAtBounds
        clip: true

        WheelHandler {
          onWheel: function(event) {
            flick.contentY = Math.max(0, Math.min(Math.max(0, flick.contentHeight - flick.height),
                                                  flick.contentY - event.angleDelta.y * 0.5))
          }
        }

        Column {
          id: column
          width: flick.width
          spacing: Style.space(8)

          // Header
          RowLayout {
            width: parent.width
            spacing: Style.space(8)
            Text {
              textFormat: Text.PlainText
              text: strings.t("title")
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.subtitle
              font.bold: true
            }
            Text {
              textFormat: Text.PlainText
              text: strings.t("summary").arg(Commons.I18n.formatNumber(root.openCount)).arg(Commons.I18n.formatNumber(root.doneCount))
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              Layout.fillWidth: true
              elide: Text.ElideRight
            }
            Button {
              id: clearCompletedButton
              text: strings.t("clearCompleted")
              tooltipText: strings.t("clearCompletedTooltip")
              bordered: true
              enabled: root.completedCount > 0
              focusable: root.completedCount > 0
              opacity: root.completedCount > 0 ? 1 : 0.45
              foreground: root.foreground
              accent: root.accent
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              horizontalPadding: Style.space(8)
              verticalPadding: Style.space(4)
              onClicked: root.clearCompleted()
            }
          }

          // Filter tabs
          RowLayout {
            id: tabRow
            width: parent.width
            spacing: Style.space(6)

            Repeater {
              model: [
                { key: "all", label: strings.t("tabAll") },
                { key: "pending", label: strings.t("tabPending") },
                { key: "running", label: strings.t("tabRunning") },
                { key: "completed", label: strings.t("tabCompleted") }
              ]

              Button {
                required property var modelData
                Layout.fillWidth: true
                text: modelData.label
                selected: root.activeTab === modelData.key
                bordered: true
                foreground: root.foreground
                accent: root.accent
                fontFamily: root.fontFamily
                fontSize: Style.font.caption
                verticalPadding: Style.space(4)
                onClicked: root.activeTab = modelData.key
              }
            }
          }

          // Add a task
          Column {
            width: parent.width
            spacing: Style.space(6)

            TextField {
              id: newField
              width: parent.width
              placeholderText: strings.t("addPlaceholder")
              foreground: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.body
              onTextChanged: root.newTitle = text
              onAccepted: root.addTask()
              Keys.onEscapePressed: function(event) { event.accepted = true; root.close() }
            }

            RowLayout {
              width: parent.width
              spacing: Style.space(4)

              Repeater {
                model: [
                  { key: "low", label: strings.t("priorityLow") },
                  { key: "medium", label: strings.t("priorityMedium") },
                  { key: "high", label: strings.t("priorityHigh") }
                ]
                delegate: Rectangle {
                  id: prioChip
                  required property var modelData
                  readonly property bool selected: root.newPriority === modelData.key
                  readonly property color chipColor: root.priorityColor(modelData.key)
                  implicitWidth: chipText.implicitWidth + Style.space(16)
                  implicitHeight: chipText.implicitHeight + Style.space(8)
                  radius: height / 2
                  color: selected ? Style.selectedFillFor(chipColor, chipColor) : "transparent"
                  border.width: Style.normalBorderWidth
                  border.color: chipColor
                  opacity: selected ? 1 : 0.75
                  Text {
                    id: chipText
                    anchors.centerIn: parent
                    textFormat: Text.PlainText
                    text: prioChip.modelData.label
                    color: prioChip.chipColor
                    font.family: root.fontFamily
                    font.pixelSize: Style.font.caption
                    font.bold: prioChip.selected
                  }
                  MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.newPriority = prioChip.modelData.key
                  }
                }
              }

              Item { Layout.fillWidth: true }

              PanelActionButton {
                id: addButton
                iconText: "󰐕"
                tooltipText: strings.t("add")
                foreground: root.foreground
                fontFamily: root.fontFamily
                enabled: root.newTitle.trim() !== ""
                onClicked: root.addTask()
              }
            }
          }

          // Task list
          Repeater {
            model: root.filteredTasks
            delegate: TaskRow {
              required property var modelData
              task: modelData
              rowWidth: column.width
            }
          }

          Text {
            width: parent.width
            visible: root.filteredTasks.length === 0
            horizontalAlignment: Text.AlignHCenter
            textFormat: Text.PlainText
            text: root.emptyTabText()
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            topPadding: Style.space(12)
            bottomPadding: Style.space(12)
          }
        }
      }

      Popup {
        id: priorityPopup
        parent: contentRoot
        width: {
          var w = Style.space(128)
          for (var i = 0; i < priorityMenuRepeater.count; i++) {
            var item = priorityMenuRepeater.itemAt(i)
            if (item) w = Math.max(w, item.contentWidth + padding * 2)
          }
          return Math.ceil(w)
        }
        implicitHeight: Math.max(priorityMenuColumn.implicitHeight, root.priorityOptions.length * Style.spacing.popupRowHeight) + padding * 2
        padding: Style.spacing.sm + Style.normalBorderWidth
        modal: true
        dim: false
        focus: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside

        readonly property string currentPriority: {
          for (var i = 0; i < root.tasks.length; i++) {
            if (root.tasks[i].id === root.priorityMenuTaskId) return root.tasks[i].priority || "medium"
          }
          return "medium"
        }

        onOpenedChanged: {
          if (opened) {
            Qt.callLater(function() { priorityMenuColumn.forceActiveFocus() })
          }
        }

        background: BorderSurface {
          color: Commons.Color.popups.background
          borderSpec: Border.surfaceSpec("popups", "border", Commons.Color.popups.border, Style.normalBorderWidth)
          radius: Style.cornerRadius
        }

        contentItem: Column {
          id: priorityMenuColumn
          width: priorityPopup.availableWidth
          focus: true
          Keys.priority: Keys.BeforeItem
          Keys.onPressed: function(event) {
            if (event.key === Qt.Key_Escape) {
              priorityPopup.close()
              event.accepted = true
            } else if (event.key === Qt.Key_Down || event.text === "j") {
              root.priorityMenuIndex = Math.min(root.priorityOptions.length - 1, root.priorityMenuIndex + 1)
              event.accepted = true
            } else if (event.key === Qt.Key_Up || event.text === "k") {
              root.priorityMenuIndex = Math.max(0, root.priorityMenuIndex - 1)
              event.accepted = true
            } else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
              var opt = root.priorityOptions[root.priorityMenuIndex]
              if (opt) root.setPriority(root.priorityMenuTaskId, opt.key)
              priorityPopup.close()
              event.accepted = true
            }
          }

          Repeater {
            id: priorityMenuRepeater
            model: root.priorityOptions
            delegate: PopupMenuRow {
              required property var modelData
              required property int index
              width: priorityMenuColumn.width
              text: modelData.label
              checked: priorityPopup.currentPriority === modelData.key
              highlighted: root.priorityMenuIndex === index
              HoverHandler {
                onHoveredChanged: if (hovered) root.priorityMenuIndex = index
              }
              onTriggered: {
                root.setPriority(root.priorityMenuTaskId, modelData.key)
                priorityPopup.close()
              }
            }
          }
        }
      }
    }
  }

  component TaskRow: Item {
    id: row
    property var task: ({})
    property real rowWidth: 0
    readonly property bool editing: root.editingId === task.id
    readonly property bool finished: root.isCompletedTask(task)
    width: rowWidth
    implicitHeight: body.implicitHeight + Style.space(10)

    Column {
      id: body
      width: parent.width
      spacing: Style.space(6)
      opacity: row.finished ? 0.55 : 1

      RowLayout {
        width: parent.width
        spacing: Style.space(6)

        // Priority dropdown trigger: click to open Low / Medium / High menu.
        Rectangle {
          id: chip
          readonly property color chipColor: root.priorityColor(row.task.priority)
          readonly property bool menuOpen: root.priorityMenuOpen && root.priorityMenuTaskId === row.task.id
          implicitWidth: chipRow.implicitWidth + Style.space(14)
          implicitHeight: chipRow.implicitHeight + Style.space(6)
          radius: height / 2
          color: (chipMouse.containsMouse || chip.activeFocus || chip.menuOpen)
            ? Style.hoverFillFor(chip.chipColor, chip.chipColor)
            : "transparent"
          border.width: Style.normalBorderWidth
          border.color: chip.chipColor
          activeFocusOnTab: true

          Keys.onPressed: function(event) {
            if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter
                || event.key === Qt.Key_Space || event.key === Qt.Key_Down) {
              root.openPriorityMenu(row.task, chip)
              event.accepted = true
            }
          }

          Row {
            id: chipRow
            anchors.centerIn: parent
            spacing: Style.space(4)
            Text {
              id: chipLabel
              textFormat: Text.PlainText
              text: root.priorityLabel(row.task.priority)
              color: chip.chipColor
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              font.bold: row.task.priority === "high"
            }
            Text {
              textFormat: Text.PlainText
              text: "󰅀"
              color: chip.chipColor
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
            }
          }
          MouseArea {
            id: chipMouse
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: root.openPriorityMenu(row.task, chip)
          }
        }

        Column {
          Layout.fillWidth: true
          spacing: Style.space(2)
          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: row.task.title || ""
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            font.bold: row.task.status === "running"
            elide: Text.ElideRight
            maximumLineCount: 2
            wrapMode: Text.Wrap
          }
          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: root.statusLabel(row.task) + (row.task.parentId ? " · " + strings.t("subtaskOf").arg(row.task.parentId) : "")
            color: row.task.status === "failed" ? root.urgent : root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            elide: Text.ElideRight
          }
        }

        PanelActionButton {
          iconText: "󰏫"
          tooltipText: strings.t("edit")
          foreground: root.foreground
          fontFamily: root.fontFamily
          onClicked: {
            if (row.editing) root.cancelEdit()
            else root.startEdit(row.task)
          }
        }
        PanelActionButton {
          iconText: "󰆴"
          tooltipText: strings.t("delete")
          foreground: root.foreground
          fontFamily: root.fontFamily
          onClicked: root.deleteTask(row.task)
        }
      }

      // Inline edit form
      Column {
        visible: row.editing
        width: parent.width
        spacing: Style.space(6)
        onVisibleChanged: if (row.editing) {
          editTitleField.text = root.editTitle
          editNotesField.text = root.editNotes
          editWorkdirField.text = root.editWorkdir
        }

        TextField {
          id: editTitleField
          width: parent.width
          placeholderText: strings.t("editTitle")
          foreground: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
          onTextChanged: root.editTitle = text
          Keys.onReturnPressed: function(event) { root.saveEdit(); event.accepted = true }
          Keys.onEnterPressed: function(event) { root.saveEdit(); event.accepted = true }
          Keys.onEscapePressed: function(event) { event.accepted = true; root.cancelEdit() }
        }

        TextField {
          id: editNotesField
          width: parent.width
          placeholderText: strings.t("editNotes")
          foreground: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
          onTextChanged: root.editNotes = text
          Keys.onReturnPressed: function(event) { root.saveEdit(); event.accepted = true }
          Keys.onEnterPressed: function(event) { root.saveEdit(); event.accepted = true }
          Keys.onEscapePressed: function(event) { event.accepted = true; root.cancelEdit() }
        }

        TextField {
          id: editWorkdirField
          width: parent.width
          placeholderText: strings.t("editWorkdir")
          foreground: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
          onTextChanged: root.editWorkdir = text
          Keys.onReturnPressed: function(event) { root.saveEdit(); event.accepted = true }
          Keys.onEnterPressed: function(event) { root.saveEdit(); event.accepted = true }
          Keys.onEscapePressed: function(event) { event.accepted = true; root.cancelEdit() }
        }

        RowLayout {
          width: parent.width
          spacing: Style.space(4)

          Repeater {
            model: [
              { key: "low", label: strings.t("priorityLow") },
              { key: "medium", label: strings.t("priorityMedium") },
              { key: "high", label: strings.t("priorityHigh") }
            ]
            delegate: Rectangle {
              id: editChip
              required property var modelData
              readonly property bool selected: root.editPriority === modelData.key
              readonly property color chipColor: root.priorityColor(modelData.key)
              implicitWidth: editChipText.implicitWidth + Style.space(16)
              implicitHeight: editChipText.implicitHeight + Style.space(8)
              radius: height / 2
              color: selected ? Style.selectedFillFor(chipColor, chipColor) : "transparent"
              border.width: Style.normalBorderWidth
              border.color: chipColor
              opacity: selected ? 1 : 0.75
              Text {
                id: editChipText
                anchors.centerIn: parent
                textFormat: Text.PlainText
                text: editChip.modelData.label
                color: editChip.chipColor
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: editChip.selected
              }
              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: root.editPriority = editChip.modelData.key
              }
            }
          }

          Item { Layout.fillWidth: true }

          PanelActionButton {
            iconText: "󰄬"
            tooltipText: strings.t("save")
            foreground: root.foreground
            fontFamily: root.fontFamily
            enabled: root.editTitle.trim() !== ""
            onClicked: root.saveEdit()
          }
          PanelActionButton {
            iconText: "󰅖"
            tooltipText: strings.t("cancel")
            foreground: root.foreground
            fontFamily: root.fontFamily
            onClicked: root.cancelEdit()
          }
        }
      }
    }

    PanelSeparator {
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.bottom: parent.bottom
      foreground: root.foreground
    }
  }
}

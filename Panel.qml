import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import Quickshell.Wayland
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
  readonly property string stateDirPath: {
    var overrideDir = Quickshell.env("TASKS_STATE_DIR")
    if (overrideDir && String(overrideDir) !== "") return String(overrideDir)
    var xdg = Quickshell.env("XDG_STATE_HOME")
    var home = Quickshell.env("HOME")
    var base = (xdg && String(xdg) !== "") ? String(xdg) : String(home) + "/.local/state"
    return base + "/omarchy/tasks"
  }
  readonly property string statePath: stateDirPath + "/tasks.json"
  readonly property string runtimePath: stateDirPath + "/runtime.json"

  property var tasks: []
  property string lastTasksJson: ""
  property string lastRuntimeJson: ""
  property bool queuePaused: false
  property string activeTab: "all"
  property string newTitle: ""
  property string newNotes: ""
  property string newWorkdir: ""
  property bool newPaused: false
  property bool addDetailsOpen: false
  property string newPriority: "medium"
  property string editingId: ""
  property string editTitle: ""
  property string editNotes: ""
  property string editWorkdir: ""
  property string editPriority: "medium"
  property string inspectingId: ""
  property var inspectData: null
  property bool inspectLoading: false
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
  property int approvalChoice: 1

  readonly property var pendingApprovalTask: {
    var list = root.tasks || []
    for (var i = 0; i < list.length; i++) {
      var a = list[i] && list[i].approval
      if (a && a.agent) return list[i]
    }
    return null
  }
  readonly property var pendingApproval: (root.pendingApprovalTask && root.pendingApprovalTask.approval) || ({})
  readonly property string approvalAgentId: String(root.pendingApproval.agent || "")
  readonly property string approvalAgentName: String(root.pendingApproval.agentName || root.pendingApproval.agent || "")
  readonly property string approvalModel: String(root.pendingApproval.model || "")
  readonly property string approvalReason: String(root.pendingApproval.reason || "")

  ListModel {
    id: taskListModel
  }

  readonly property var orderedTasks: {
    var rank = { high: 2, medium: 1, low: 0 }
    var statusRank = { running: 0, failed: 1, queued: 2, paused: 3, stopped: 4, done: 5, split: 5 }
    var list = (root.tasks || []).slice()
    list.sort(function(a, b) {
      var p = (rank[b.priority] || 0) - (rank[a.priority] || 0)
      if (p !== 0) return p
      var s = (statusRank[a.status] !== undefined ? statusRank[a.status] : 5)
            - (statusRank[b.status] !== undefined ? statusRank[b.status] : 5)
      if (s !== 0) return s
      var o = Number(a.order || 0) - Number(b.order || 0)
      if (o !== 0) return o
      return String(a.id).localeCompare(String(b.id))
    })
    return list
  }
  readonly property var openTasks: orderedTasks.filter(function(t) {
    return t.status === "queued" || t.status === "running" || t.status === "paused" || t.status === "stopped"
  })
  readonly property int openCount: openTasks.length
  readonly property int runningCount: tasks.filter(function(t) { return t.status === "running" }).length
  readonly property bool hasHigh: tasks.some(function(t) {
    return t.priority === "high" && (t.status === "queued" || t.status === "running")
  })
  readonly property int doneCount: tasks.filter(function(t) { return t.status === "done" }).length
  readonly property int completedCount: tasks.filter(function(t) { return root.isCompletedTask(t) }).length

  function plainTooltip(text) {
    return String(text || "").replace(/</g, "\u2039").replace(/>/g, "\u203A")
  }

  function isCompletedTask(task) {
    return !!task && (task.status === "done" || task.status === "split")
  }

  function taskMatchesTab(task, tab) {
    if (!task) return false
    if (tab === "pending") return task.status === "queued" || task.status === "paused" || task.status === "stopped" || task.status === "failed"
    if (tab === "running") return task.status === "running"
    if (tab === "completed") return root.isCompletedTask(task)
    return true
  }

  readonly property var filteredTasks: orderedTasks.filter(function(t) {
    return root.taskMatchesTab(t, root.activeTab)
  })

  onFilteredTasksChanged: root.syncTaskModel()

  function rowObjectFor(t) {
    return {
      taskId: String(t.id || ""),
      title: String(t.title || ""),
      notes: String(t.notes || ""),
      priority: String(t.priority || "medium"),
      status: String(t.status || "queued"),
      assignee: String(t.assignee || ""),
      parentId: String(t.parentId || ""),
      workdir: String(t.workdir || ""),
      approvalAgent: String((t.approval && t.approval.agent) || ""),
      complexity: Number(t.complexity || 1),
      attempts: Number(t.attempts || 0),
      handoffs: Number(t.handoffs || 0),
      lastAgent: String(t.lastAgent || ""),
      pinnedAgent: String(t.pinnedAgent || "")
    }
  }

  function syncTaskModel() {
    var target = root.filteredTasks || []
    var keepIds = ({})
    for (var i = 0; i < target.length; i++) {
      keepIds[String(target[i].id || "")] = true
    }
    for (var j = taskListModel.count - 1; j >= 0; j--) {
      if (!keepIds[taskListModel.get(j).taskId]) {
        taskListModel.remove(j)
      }
    }
    for (var k = 0; k < target.length; k++) {
      var obj = root.rowObjectFor(target[k])
      var found = -1
      for (var m = k; m < taskListModel.count; m++) {
        if (taskListModel.get(m).taskId === obj.taskId) {
          found = m
          break
        }
      }
      if (found === -1) {
        taskListModel.insert(k, obj)
      } else {
        if (found !== k) {
          taskListModel.move(found, k, 1)
        }
        var cur = taskListModel.get(k)
        for (var key in obj) {
          if (cur[key] !== obj[key]) {
            taskListModel.setProperty(k, key, obj[key])
          }
        }
      }
    }
  }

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
      if (root.inspectingId !== "") {
        root.loadInspect(root.inspectingId)
      }
    } catch (e) {
      // Keep the last good list while the file is mid-write.
    }
  }

  function parseRuntime(text) {
    var raw = String(text || "{}")
    if (raw === root.lastRuntimeJson) return
    try {
      var data = JSON.parse(raw)
      root.queuePaused = !!(data && data.paused)
      root.lastRuntimeJson = raw
    } catch (e) {
      // Ignore partial writes.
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
    ctl.command = ["/usr/bin/env", "python3", root.ctlPath].concat(next)
    ctl.running = true
  }

  function ensureDaemon() {
    if (!daemonProc.running) daemonProc.running = true
  }

  function toggleQueuePause() {
    root.runCtl([root.queuePaused ? "resume" : "pause"])
  }

  function addTask() {
    var title = root.newTitle.trim()
    if (title === "") return
    var args = ["add", "--priority=" + root.newPriority]
    if (root.newNotes.trim() !== "") args.push("--notes=" + root.newNotes.trim())
    if (root.newWorkdir.trim() !== "") args.push("--workdir=" + root.newWorkdir.trim())
    if (root.newPaused) args.push("--paused")
    args.push("--", title)
    root.runCtl(args)
    root.newTitle = ""
    root.newNotes = ""
    root.newWorkdir = ""
    root.newPaused = false
    var content = panel.loadedContent
    if (content) {
      if (content.newField) content.newField.clear()
      if (content.newNotesField) content.newNotesField.clear()
      if (content.newWorkdirField) content.newWorkdirField.clear()
    }
    root.message = ""
  }

  function startEdit(row) {
    root.editTitle = row.title || ""
    root.editNotes = row.notes || ""
    root.editWorkdir = row.workdir || ""
    root.editPriority = row.priority || "medium"
    root.editingId = row.taskId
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

  function toggleInspect(taskId) {
    if (root.inspectingId === taskId) {
      root.inspectingId = ""
      root.inspectData = null
      root.inspectLoading = false
      return
    }
    root.inspectingId = taskId
    root.inspectData = null
    root.loadInspect(taskId)
  }

  function loadInspect(taskId) {
    if (!taskId) return
    if (inspectProc.running) inspectProc.running = false
    root.inspectLoading = true
    inspectProc.command = ["/usr/bin/env", "python3", root.ctlPath, "show", taskId]
    inspectProc.running = true
  }

  function openJobFolder(jobDir) {
    if (!jobDir) return
    Quickshell.execDetached(["xdg-open", String(jobDir)])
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

  function openPriorityMenu(row, anchor) {
    var container = panel.loadedContent
    var popup = container ? container.priorityPopup : null
    if (!row || !anchor || !container || !popup) return
    root.priorityMenuTaskId = row.taskId || ""
    root.priorityMenuIndex = root.priorityIndexFor(row.priority || "medium")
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

  function deleteTask(taskId) {
    if (root.editingId === taskId) root.editingId = ""
    if (root.inspectingId === taskId) {
      root.inspectingId = ""
      root.inspectData = null
    }
    root.runCtl(["delete", taskId])
  }

  function retryTask(taskId) {
    root.runCtl(["retry", taskId])
  }

  function approveTask(taskId) {
    if (!taskId) return
    root.runCtl(["approve", String(taskId)])
  }

  function rejectTask(taskId) {
    if (!taskId) return
    root.runCtl(["reject", String(taskId)])
  }

  function decideApproval(allow) {
    var t = root.pendingApprovalTask
    if (!t) return
    if (allow) root.approveTask(String(t.id))
    else root.rejectTask(String(t.id))
  }

  function pauseTask(taskId) {
    root.runCtl(["pause", taskId])
  }

  function stopTask(taskId) {
    root.runCtl(["stop", taskId])
  }

  function startTask(taskId) {
    root.runCtl(["start", taskId])
  }

  function resumeTask(taskId) {
    root.runCtl(["resume", taskId])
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
    if (root.inspectingId !== "") {
      for (var j = 0; j < root.tasks.length; j++) {
        if (root.tasks[j].id === root.inspectingId && root.isCompletedTask(root.tasks[j])) {
          root.inspectingId = ""
          root.inspectData = null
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

  function statusLabel(status, assignee, approvalAgent) {
    if (approvalAgent && approvalAgent !== "") return strings.t("statusAwaitingApproval").arg(approvalAgent)
    if (status === "running") return strings.t("statusRunning").arg(assignee || "?")
    if (status === "done") return strings.t("statusDone")
    if (status === "split") return strings.t("statusSplit")
    if (status === "failed") return strings.t("statusFailed")
    if (status === "paused") return strings.t("statusPaused")
    if (status === "stopped") return strings.t("statusStopped")
    return assignee ? strings.t("statusQueuedFor").arg(assignee) : strings.t("statusQueued")
  }

  function fullStatusText(status, assignee, parentId, approvalAgent) {
    var base = root.statusLabel(status, assignee, approvalAgent)
    if (parentId && parentId !== "") {
      return strings.t("statusWithParent").arg(base).arg(parentId)
    }
    return base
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

  FileView {
    id: runtimeFile
    path: root.runtimePath
    watchChanges: true
    printErrors: false
    onLoaded: root.parseRuntime(text())
    onFileChanged: reload()
    onLoadFailed: {
      root.queuePaused = false
      root.lastRuntimeJson = ""
    }
  }

  // Atomic renames replace the watched inode; poll only when open or active.
  Timer {
    interval: (root.opened || root.openCount > 0 || root.runningCount > 0) ? 1500 : 5000
    repeat: true
    running: root.opened || root.openCount > 0 || root.runningCount > 0 || root.pendingApprovalTask !== null
    onTriggered: {
      if (!tasksFile.loading) tasksFile.reload()
      if (!runtimeFile.loading) runtimeFile.reload()
    }
  }

  Process {
    id: ctl
    stderr: StdioCollector {
      id: ctlStderr
      waitForEnd: true
    }
    onExited: function(exitCode) {
      if (exitCode !== 0) {
        var err = String(ctlStderr.text || "").trim()
        root.message = err !== "" ? err : strings.t("commandFailed").arg(exitCode)
      } else {
        root.message = ""
      }
      tasksFile.reload()
      runtimeFile.reload()
      root.pumpCtl()
    }
  }

  Process {
    id: inspectProc
    stdout: StdioCollector {
      id: inspectStdout
      waitForEnd: true
    }
    stderr: StdioCollector {
      id: inspectStderr
      waitForEnd: true
    }
    onExited: function(exitCode) {
      root.inspectLoading = false
      if (exitCode === 0) {
        try {
          root.inspectData = JSON.parse(String(inspectStdout.text || "{}"))
        } catch (e) {
          root.inspectData = null
        }
      } else {
        var err = String(inspectStderr.text || "").trim()
        if (err !== "") root.message = err
      }
    }
  }

  Process {
    id: daemonProc
    command: ["/usr/bin/env", "python3", root.ctlPath, "ensure-daemon"]
    stderr: StdioCollector {
      id: daemonStderr
      waitForEnd: true
    }
    onExited: function(exitCode) {
      if (exitCode !== 0) {
        var err = String(daemonStderr.text || "").trim()
        root.message = err !== "" ? err : strings.t("commandFailed").arg(exitCode)
      }
    }
  }

  Component.onCompleted: {
    root.ensureDaemon()
    tasksFile.reload()
    runtimeFile.reload()
  }

  onOpenedChanged: {
    if (opened) {
      root.ensureDaemon()
      tasksFile.reload()
      runtimeFile.reload()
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
    tooltipText: root.plainTooltip(
      root.queuePaused
        ? strings.t("tooltipPaused")
        : (root.openCount > 0
            ? strings.tn("tooltipOpen", root.openCount).arg(Commons.I18n.formatNumber(root.openCount))
            : strings.t("tooltipIdle"))
    )
    onPressed: function(buttonCode) {
      if (buttonCode === Qt.RightButton) root.ensureDaemon()
      else root.toggle()
    }
  }

  // Full-screen approval dialog shown whenever a task wants to use an agent
  // that needs explicit permission (agy / Antigravity). The task stays halted
  // until the user chooses Allow or Reject.
  OverlayWindow {
    id: approvalOverlay
    shown: root.pendingApprovalTask !== null
    WlrLayershell.namespace: "manyeeter-tasks-approval"

    onShownChanged: {
      if (shown) {
        root.approvalChoice = 1
        Qt.callLater(function() { approvalKeys.forceActiveFocus() })
      }
    }

    Rectangle {
      anchors.fill: parent
      color: Util.alpha(Commons.Color.background, 0.72)
    }

    MouseArea {
      anchors.fill: parent
      acceptedButtons: Qt.LeftButton | Qt.RightButton
      onClicked: {}
    }

    BorderSurface {
      id: approvalCard
      readonly property real maxCardHeight: Math.max(Style.space(200), approvalOverlay.height - Style.gapsOut * 2)
      width: Math.min(Style.space(520), approvalOverlay.width - Style.gapsOut * 2)
      height: Math.min(approvalColumn.implicitHeight + contentTopInset + contentBottomInset, maxCardHeight)
      anchors.centerIn: parent
      radius: Style.cornerRadius
      color: Commons.Color.popups.background
      borderSpec: Border.surfaceSpec("popups", "border", Commons.Color.popups.border, Style.normalBorderWidth)
      padding: Style.spacing.popupPadding

      Item {
        id: approvalKeys
        anchors.fill: parent
        focus: true
        Keys.priority: Keys.BeforeItem
        Keys.onPressed: function(event) {
          if (event.key === Qt.Key_Escape) {
            root.approvalChoice = 0
            root.decideApproval(false)
            event.accepted = true
          } else if (event.key === Qt.Key_Left || event.text === "h") {
            root.approvalChoice = 0
            event.accepted = true
          } else if (event.key === Qt.Key_Right || event.text === "l") {
            root.approvalChoice = 1
            event.accepted = true
          } else if (event.key === Qt.Key_Tab || event.key === Qt.Key_Backtab) {
            root.approvalChoice = root.approvalChoice === 0 ? 1 : 0
            event.accepted = true
          } else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space) {
            root.decideApproval(root.approvalChoice === 1)
            event.accepted = true
          }
        }
      }

      Flickable {
        id: approvalFlick
        anchors.fill: parent
        anchors.topMargin: approvalCard.contentTopInset
        anchors.rightMargin: approvalCard.contentRightInset
        anchors.bottomMargin: approvalCard.contentBottomInset
        anchors.leftMargin: approvalCard.contentLeftInset
        contentWidth: width
        contentHeight: approvalColumn.implicitHeight
        boundsBehavior: Flickable.StopAtBounds
        clip: true
        interactive: contentHeight > height

        Column {
          id: approvalColumn
          width: approvalFlick.width
          spacing: Style.space(8)

          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("approvalTitle").arg(root.approvalAgentName || root.approvalAgentId)
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.subtitle
            font.bold: true
            wrapMode: Text.Wrap
          }

          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("approvalHint")
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.Wrap
          }

          PanelSeparator { foreground: root.foreground }

          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: String((root.pendingApprovalTask && root.pendingApprovalTask.title) || "")
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            font.bold: true
            wrapMode: Text.Wrap
          }

          RowLayout {
            width: parent.width
            spacing: Style.space(12)
            Text {
              textFormat: Text.PlainText
              text: strings.t("approvalPriority").arg(root.priorityLabel(String((root.pendingApprovalTask && root.pendingApprovalTask.priority) || "medium")))
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
            }
            Text {
              textFormat: Text.PlainText
              text: strings.t("approvalStatus").arg(root.statusLabel(
                String((root.pendingApprovalTask && root.pendingApprovalTask.status) || "queued"),
                String((root.pendingApprovalTask && root.pendingApprovalTask.assignee) || ""),
                ""))
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
            }
            Item { Layout.fillWidth: true }
          }

          Text {
            visible: !!String((root.pendingApprovalTask && root.pendingApprovalTask.workdir) || "")
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("approvalFolder").arg(String((root.pendingApprovalTask && root.pendingApprovalTask.workdir) || ""))
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            elide: Text.ElideMiddle
          }

          PanelSeparator { foreground: root.foreground }

          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("approvalAgent").arg(root.approvalAgentName || root.approvalAgentId)
            color: root.accent
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            font.bold: true
            elide: Text.ElideRight
          }

          Text {
            visible: root.approvalModel !== ""
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("approvalModel").arg(root.approvalModel)
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            elide: Text.ElideMiddle
          }

          Text {
            visible: root.approvalReason !== ""
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("approvalReason").arg(root.approvalReason)
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.Wrap
          }

          Text {
            visible: !!String((root.pendingApprovalTask && root.pendingApprovalTask.notes) || "").trim()
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("approvalNotes") + ": " + String((root.pendingApprovalTask && root.pendingApprovalTask.notes) || "").trim()
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.Wrap
            maximumLineCount: 8
            elide: Text.ElideRight
          }

          RowLayout {
            width: parent.width
            spacing: Style.space(8)
            Item { Layout.fillWidth: true }
            Button {
              text: strings.t("reject")
              bordered: true
              selected: root.approvalChoice === 0
              hasCursor: root.approvalChoice === 0
              foreground: root.urgent
              accent: root.urgent
              fontFamily: root.fontFamily
              fontSize: Style.font.body
              horizontalPadding: Style.space(16)
              verticalPadding: Style.space(8)
              onClicked: root.decideApproval(false)
            }
            Button {
              text: strings.t("allow")
              bordered: true
              selected: root.approvalChoice === 1
              hasCursor: root.approvalChoice === 1
              foreground: root.accent
              accent: root.accent
              fontFamily: root.fontFamily
              fontSize: Style.font.body
              horizontalPadding: Style.space(16)
              verticalPadding: Style.space(8)
              onClicked: root.decideApproval(true)
            }
          }
        }
      }
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    contentWidth: panel.fittedContentWidth(Style.space(420))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight, Style.space(760))

    content: Item {
      id: contentRoot
      property alias priorityPopup: priorityPopup
      property alias newField: newField
      property alias newNotesField: newNotesField
      property alias newWorkdirField: newWorkdirField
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
            spacing: Style.space(6)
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
              text: {
                var openPart = strings.tn("summaryOpen", root.openCount).arg(Commons.I18n.formatNumber(root.openCount))
                var donePart = strings.tn("summaryDone", root.doneCount).arg(Commons.I18n.formatNumber(root.doneCount))
                return root.queuePaused
                  ? strings.t("summaryPairPaused").arg(openPart).arg(donePart)
                  : strings.t("summaryPair").arg(openPart).arg(donePart)
              }
              color: root.queuePaused ? root.urgent : root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              Layout.fillWidth: true
              elide: Text.ElideRight
            }
            PanelActionButton {
              id: pauseQueueButton
              iconText: root.queuePaused ? "󰐊" : "󰏤"
              tooltipText: root.queuePaused ? strings.t("resumeQueue") : strings.t("pauseQueue")
              foreground: root.queuePaused ? root.urgent : root.foreground
              hoverColor: root.queuePaused ? root.accent : root.urgent
              bordered: true
              fontFamily: root.fontFamily
              onClicked: root.toggleQueuePause()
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

          // Inline error banner
          BorderSurface {
            visible: root.message !== ""
            width: parent.width
            implicitHeight: errorRow.implicitHeight + Style.space(12)
            radius: Style.cornerRadius
            color: Style.hoverFillFor(root.urgent, root.urgent)
            borderSpec: Border.controlSpec("normal", root.urgent, root.urgent)

            RowLayout {
              id: errorRow
              anchors.fill: parent
              anchors.margins: Style.space(6)
              spacing: Style.space(6)
              Text {
                Layout.fillWidth: true
                textFormat: Text.PlainText
                text: root.message
                color: root.urgent
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.Wrap
              }
              PanelActionButton {
                iconText: "󰅖"
                tooltipText: strings.t("dismiss")
                foreground: root.urgent
                hoverColor: root.urgent
                fontFamily: root.fontFamily
                onClicked: root.message = ""
              }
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

            Column {
              visible: root.addDetailsOpen
              width: parent.width
              spacing: Style.space(6)

              TextField {
                id: newWorkdirField
                width: parent.width
                placeholderText: strings.t("editWorkdir")
                foreground: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.body
                onTextChanged: root.newWorkdir = text
                Keys.onEscapePressed: function(event) { event.accepted = true; root.addDetailsOpen = false }
              }

              TextField {
                id: newNotesField
                width: parent.width
                placeholderText: strings.t("editNotes")
                foreground: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.body
                onTextChanged: root.newNotes = text
                Keys.onEscapePressed: function(event) { event.accepted = true; root.addDetailsOpen = false }
              }

              Button {
                id: holdChip
                text: strings.t("addHold")
                selected: root.newPaused
                bordered: true
                foreground: root.newPaused ? root.urgent : root.foreground
                accent: root.urgent
                fontFamily: root.fontFamily
                fontSize: Style.font.caption
                horizontalPadding: Style.space(8)
                verticalPadding: Style.space(4)
                onClicked: root.newPaused = !root.newPaused
              }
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
                delegate: Button {
                  required property var modelData
                  readonly property color chipColor: root.priorityColor(modelData.key)
                  text: modelData.label
                  selected: root.newPriority === modelData.key
                  bordered: true
                  foreground: chipColor
                  accent: chipColor
                  fontFamily: root.fontFamily
                  fontSize: Style.font.caption
                  horizontalPadding: Style.space(8)
                  verticalPadding: Style.space(4)
                  onClicked: root.newPriority = modelData.key
                }
              }

              Item { Layout.fillWidth: true }

              PanelActionButton {
                id: detailsButton
                iconText: root.addDetailsOpen ? "󰅃" : "󰍉"
                tooltipText: strings.t("addDetails")
                foreground: root.addDetailsOpen ? root.accent : root.foreground
                fontFamily: root.fontFamily
                onClicked: root.addDetailsOpen = !root.addDetailsOpen
              }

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

          // Task list (incrementally synced ListModel preserves delegate focus/edit state)
          Repeater {
            model: taskListModel
            delegate: TaskRow {
              rowWidth: column.width
            }
          }

          Text {
            width: parent.width
            visible: taskListModel.count === 0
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
    required property string taskId
    required property string title
    required property string notes
    required property string priority
    required property string status
    required property string assignee
    required property string parentId
    required property string workdir
    required property string approvalAgent
    required property int complexity
    required property int attempts
    required property int handoffs
    required property string lastAgent
    required property string pinnedAgent
    property real rowWidth: 0
    readonly property bool editing: root.editingId === taskId
    readonly property bool inspecting: root.inspectingId === taskId
    readonly property bool finished: status === "done" || status === "split"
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
        Button {
          id: chip
          readonly property color chipColor: root.priorityColor(row.priority)
          readonly property bool menuOpen: root.priorityMenuOpen && root.priorityMenuTaskId === row.taskId
          text: root.priorityLabel(row.priority)
          iconText: "󰅀"
          iconSize: Style.font.caption
          bordered: true
          focusable: true
          hasCursor: chip.menuOpen
          foreground: chipColor
          accent: chipColor
          fontFamily: root.fontFamily
          fontSize: Style.font.caption
          horizontalPadding: Style.space(8)
          verticalPadding: Style.space(4)
          onClicked: root.openPriorityMenu(row, chip)
          Keys.onDownPressed: function(event) {
            root.openPriorityMenu(row, chip)
            event.accepted = true
          }
        }

        Column {
          Layout.fillWidth: true
          spacing: Style.space(2)
          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: row.title
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            font.bold: row.status === "running"
            elide: Text.ElideRight
            maximumLineCount: 2
            wrapMode: Text.Wrap
          }
          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: root.fullStatusText(row.status, row.assignee, row.parentId, row.approvalAgent)
            color: (row.status === "failed" || row.approvalAgent !== "") ? root.urgent : root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            elide: Text.ElideRight
          }
        }

        PanelActionButton {
          visible: row.approvalAgent !== ""
          iconText: "󰄬"
          tooltipText: strings.t("allow")
          foreground: root.accent
          hoverColor: root.accent
          fontFamily: root.fontFamily
          onClicked: root.approveTask(row.taskId)
        }
        PanelActionButton {
          visible: row.approvalAgent !== ""
          iconText: "󰅖"
          tooltipText: strings.t("reject")
          foreground: root.urgent
          hoverColor: root.urgent
          fontFamily: root.fontFamily
          onClicked: root.rejectTask(row.taskId)
        }
        PanelActionButton {
          visible: row.status === "failed"
          iconText: "󰑐"
          tooltipText: strings.t("retryTask")
          foreground: root.urgent
          hoverColor: root.accent
          fontFamily: root.fontFamily
          onClicked: root.retryTask(row.taskId)
        }
        PanelActionButton {
          visible: row.status === "running" || row.status === "queued"
          iconText: "󰏤"
          tooltipText: strings.t("pauseTask")
          foreground: root.foreground
          hoverColor: root.urgent
          fontFamily: root.fontFamily
          onClicked: root.pauseTask(row.taskId)
        }
        PanelActionButton {
          visible: row.status === "paused"
          iconText: "󰐊"
          tooltipText: strings.t("resumeTask")
          foreground: root.accent
          hoverColor: root.accent
          fontFamily: root.fontFamily
          onClicked: root.resumeTask(row.taskId)
        }
        PanelActionButton {
          visible: row.status === "stopped"
          iconText: "󰐊"
          tooltipText: strings.t("startTask")
          foreground: root.accent
          hoverColor: root.accent
          fontFamily: root.fontFamily
          onClicked: root.startTask(row.taskId)
        }
        PanelActionButton {
          visible: row.status === "running" || row.status === "queued" || row.status === "paused" || row.status === "stopped"
          iconText: "󰓛"
          tooltipText: strings.t("stopTask")
          foreground: root.foreground
          hoverColor: root.urgent
          fontFamily: root.fontFamily
          onClicked: root.stopTask(row.taskId)
        }
        PanelActionButton {
          iconText: row.inspecting ? "󰅃" : "󰈈"
          tooltipText: strings.t("inspectTask")
          foreground: row.inspecting ? root.accent : root.foreground
          fontFamily: root.fontFamily
          onClicked: root.toggleInspect(row.taskId)
        }
        PanelActionButton {
          iconText: "󰏫"
          tooltipText: strings.t("edit")
          foreground: root.foreground
          fontFamily: root.fontFamily
          onClicked: {
            if (row.editing) root.cancelEdit()
            else root.startEdit(row)
          }
        }
        PanelActionButton {
          iconText: "󰆴"
          tooltipText: strings.t("delete")
          foreground: root.foreground
          hoverColor: root.urgent
          fontFamily: root.fontFamily
          onClicked: root.deleteTask(row.taskId)
        }
      }

      // Inspector card
      BorderSurface {
        visible: row.inspecting
        width: parent.width
        implicitHeight: inspectCol.implicitHeight + Style.space(12)
        radius: Style.cornerRadius
        color: Style.controlFill(false, false, root.foreground, root.accent)
        borderSpec: Border.controlSpec("normal", root.foreground, root.accent)

        Column {
          id: inspectCol
          anchors.left: parent.left
          anchors.right: parent.right
          anchors.top: parent.top
          anchors.margins: Style.space(6)
          spacing: Style.space(4)

          RowLayout {
            width: parent.width
            spacing: Style.space(6)
            Text {
              Layout.fillWidth: true
              textFormat: Text.PlainText
              text: strings.t("inspectComplexity").arg(Commons.I18n.formatNumber(row.complexity))
                    + " · "
                    + strings.t("inspectAttempts").arg(Commons.I18n.formatNumber(row.attempts)).arg(Commons.I18n.formatNumber(row.handoffs))
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              elide: Text.ElideRight
            }
            PanelActionButton {
              visible: !!(root.inspectData && root.inspectData.jobDir)
              iconText: "󰝰"
              tooltipText: strings.t("openJobFolder")
              foreground: root.foreground
              fontFamily: root.fontFamily
              onClicked: root.openJobFolder(root.inspectData.jobDir)
            }
          }

          Text {
            visible: row.workdir !== ""
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("inspectWorkdir").arg(row.workdir)
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            elide: Text.ElideMiddle
          }

          Text {
            visible: row.lastAgent !== ""
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("inspectLastAgent").arg(row.lastAgent)
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
          }

          Text {
            visible: row.pinnedAgent !== ""
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("inspectPinnedAgent").arg(row.pinnedAgent)
            color: root.accent
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
          }

          Text {
            visible: row.notes !== ""
            width: parent.width
            textFormat: Text.PlainText
            text: row.notes
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.Wrap
            maximumLineCount: 4
            elide: Text.ElideRight
          }

          Text {
            visible: !!(root.inspectData && root.inspectData.result)
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("inspectResult") + ": " + String((root.inspectData && root.inspectData.result) || "")
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.Wrap
            maximumLineCount: 6
            elide: Text.ElideRight
          }

          Text {
            visible: !!(root.inspectData && !root.inspectData.result && root.inspectData.progress)
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("inspectProgress") + ": " + String((root.inspectData && root.inspectData.progress) || "")
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.Wrap
            maximumLineCount: 5
            elide: Text.ElideRight
          }

          Text {
            visible: !!(root.inspectData && !root.inspectData.result && !root.inspectData.progress && root.inspectData.logTail)
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("inspectLogs") + ": " + String((root.inspectData && root.inspectData.logTail) || "")
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.Wrap
            maximumLineCount: 5
            elide: Text.ElideRight
          }

          Text {
            visible: !root.inspectLoading && root.inspectData !== null && !root.inspectData.result && !root.inspectData.progress && !root.inspectData.logTail
            width: parent.width
            textFormat: Text.PlainText
            text: strings.t("inspectEmpty")
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
          }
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

        BorderSurface {
          width: parent.width
          implicitHeight: Math.max(Style.space(56), Math.min(Style.space(140), editNotesField.contentHeight + editNotesField.topPadding + editNotesField.bottomPadding))
          radius: Style.cornerRadius
          color: Style.controlFill(editNotesField.activeFocus, editNotesField.hovered, root.foreground, root.accent)
          borderSpec: Border.controlSpec(
            editNotesField.activeFocus ? "focus" : (editNotesField.hovered ? "hover-cursor" : "normal"),
            root.foreground,
            root.accent
          )

          TextArea {
            id: editNotesField
            anchors.fill: parent
            placeholderText: strings.t("editNotesHint")
            placeholderTextColor: Qt.darker(root.foreground, 1.6)
            color: root.foreground
            selectionColor: Style.selectionFillFor(root.foreground, root.accent)
            selectedTextColor: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            wrapMode: TextEdit.Wrap
            background: null
            leftPadding: Style.spacing.controlPaddingX
            rightPadding: Style.spacing.controlPaddingX
            topPadding: Style.spacing.inputPaddingY
            bottomPadding: Style.spacing.inputPaddingY
            onTextChanged: root.editNotes = text
            Keys.onPressed: function(event) {
              if ((event.key === Qt.Key_Return || event.key === Qt.Key_Enter) && (event.modifiers & Qt.ControlModifier)) {
                root.saveEdit()
                event.accepted = true
              } else if (event.key === Qt.Key_Escape) {
                root.cancelEdit()
                event.accepted = true
              }
            }
          }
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
            delegate: Button {
              required property var modelData
              readonly property color chipColor: root.priorityColor(modelData.key)
              text: modelData.label
              selected: root.editPriority === modelData.key
              bordered: true
              foreground: chipColor
              accent: chipColor
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              horizontalPadding: Style.space(8)
              verticalPadding: Style.space(4)
              onClicked: root.editPriority = modelData.key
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

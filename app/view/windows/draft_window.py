from __future__ import annotations

from pathlib import Path
from shutil import disk_usage
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from PySide6.QtCore import QEvent, QFileInfo, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QFont, QGuiApplication
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFileIconProvider, QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    BodyLabel, CaptionLabel, CompactSpinBox, Dialog, FluentIcon, LineEdit, Slider, StrongBodyLabel, TransparentToolButton, isDarkTheme,
    setFont,
)

from app.config.cfg import cfg
from app.format import toReadableSize
from app.i18n import toLocalizedError
from app.models.task import TaskError
from app.view.components.editors import FolderPicker, addRecentFolder
from app.view.components.glass import WINDOW_SHADOW, GlassBadge, GlassButton, GlassCard, GlassWindow, toStatusColor

if TYPE_CHECKING:
    from app.models.task import Task
    from app.services.feature_service import FeatureService
    from app.services.task_service import TaskService

WINDOW_WIDTH = 580
CAPTION_WIDTH = 76


def toMutedStyle(label: QLabel) -> None:
    label.setTextColor(QColor(0, 0, 0, 150), QColor(255, 255, 255, 160))


def toFreeSpace(folder: Path) -> int | None:
    # 文件夹可能还没创建，向上找到第一个存在的目录
    for path in (folder, *folder.parents):
        try:
            return disk_usage(path).free
        except OSError:
            continue
    return None


def toSubworkerCount(task: Task) -> int | None:
    """任务的步骤支持多连接时返回连接数，否则返回 None。"""
    return next((step.subworkerCount for step in task.steps if hasattr(step, "subworkerCount")), None)


class DraftWindow(GlassWindow):
    """浏览器接管的下载在开始前先在这里确认文件名、保存位置和连接数。

    各 FeaturePack 的草稿卡片（画质、截取片段、封面、选择文件等）嵌在文件卡片底部。
    卡片会直接修改任务，例如解析出视频标题后改名，所以用户编辑前名称框一直跟随任务。
    """

    def __init__(self, task: Task, taskService: TaskService, featureService: FeatureService):
        super().__init__()
        self._task = task
        self._taskService = taskService
        self._featureService = featureService
        self._isPositioned = False
        self._isNameEdited = False
        self._canSetConnections = toSubworkerCount(task) is not None

        self.titleLabel = StrongBodyLabel(self.tr("新的下载"), self)
        self.closeButton = TransparentToolButton(FluentIcon.CLOSE, self)

        self.fileCard = GlassCard(self)
        self.iconLabel = QLabel(self.fileCard)
        self.nameEdit = LineEdit(self.fileCard)
        self.infoLabel = CaptionLabel(self.fileCard)
        self.resumableBadge = GlassBadge(self.fileCard)
        self.urlLabel = CaptionLabel(self.fileCard)
        self.copyButton = TransparentToolButton(FluentIcon.COPY, self.fileCard)
        self.packCard = featureService.draftCard(task, self.fileCard)

        self.optionCard = GlassCard(self)
        self.folderCaption = BodyLabel(self.tr("保存到"), self.optionCard)
        self.folderPicker = FolderPicker(lambda: cfg.downloadFolder.value, self.tr("默认"), self.optionCard)
        self.spaceLabel = CaptionLabel(self.optionCard)
        self.connectionCaption = BodyLabel(self.tr("连接数"), self.optionCard)
        self.connectionSlider = Slider(Qt.Orientation.Horizontal, self.optionCard)
        self.connectionBox = CompactSpinBox(self.optionCard)

        self.errorLabel = CaptionLabel(self)
        self.changeFolderButton = GlassButton(self.tr("更改默认文件夹"), FluentIcon.FOLDER, parent=self)
        self.cancelButton = GlassButton(self.tr("取消"), parent=self)
        self.laterButton = GlassButton(self.tr("稍后下载"), FluentIcon.HISTORY, parent=self)
        self.startButton = GlassButton(self.tr("开始下载"), FluentIcon.DOWNLOAD, isPrimary=True, parent=self)
        self.refreshTimer = QTimer(self)

        self._initWidget()
        self._initLayout()
        self._bind()
        self._refreshSpace()

    def _initWidget(self) -> None:
        task = self._task
        icon = QFileIconProvider().icon(QFileInfo(task.name))
        self.setWindowIcon(icon)
        self.setWindowTitle(self.tr("新的下载"))
        self.setFixedWidth(WINDOW_WIDTH)

        self.closeButton.setFixedSize(30, 30)
        self.closeButton.setIconSize(self.closeButton.iconSize() * 0.8)
        self.iconLabel.setPixmap(icon.pixmap(48, 48))
        self.iconLabel.setFixedSize(48, 48)
        setFont(self.nameEdit, 15, QFont.Weight.DemiBold)
        self.nameEdit.setText(task.name)
        self.nameEdit.setClearButtonEnabled(True)

        self._refreshInfo()
        toMutedStyle(self.infoLabel)
        if task.canPause:
            done = QColor(108, 203, 95) if isDarkTheme() else QColor(15, 123, 15)
            self.resumableBadge.setStatus(self.tr("支持断点续传"), done)
        else:
            self.resumableBadge.setStatus(self.tr("不支持断点续传"), toStatusColor(True, False))
        toMutedStyle(self.urlLabel)
        self.urlLabel.setToolTip(task.url)
        self.copyButton.setFixedSize(28, 28)
        self.copyButton.setToolTip(self.tr("复制下载链接"))
        if self.packCard is not None:
            # 名称和大小已显示在上方，卡片只保留各 FeaturePack 的工具按钮
            card = self.packCard
            for widget in (card.iconLabel, card.nameLabel, card.nameEdit, card.sizeLabel):
                widget.hide()
            optionLabel = CaptionLabel(self.tr("下载选项"), card)
            toMutedStyle(optionLabel)
            card.layout().insertWidget(0, optionLabel)
            card.layout().insertStretch(1, 1)
            card.installEventFilter(self)

        for caption in (self.folderCaption, self.connectionCaption):
            caption.setFixedWidth(CAPTION_WIDTH)
        self.folderPicker.setPath(str(task.outputFolder))
        for widget in (self.connectionSlider, self.connectionBox):
            widget.setRange(*cfg.preBlockNum.range)
            widget.setValue(cfg.preBlockNum.value)
        self.connectionBox.setFixedWidth(96)
        for widget in (self.connectionCaption, self.connectionSlider, self.connectionBox):
            widget.setVisible(self._canSetConnections)
        self.refreshTimer.setInterval(500)

        self.errorLabel.setTextColor(QColor(196, 43, 28), QColor(255, 153, 164))
        self.errorLabel.setWordWrap(True)
        self.errorLabel.hide()
        self.changeFolderButton.hide()

    def _initLayout(self) -> None:
        header = QHBoxLayout()
        header.addWidget(self.titleLabel)
        header.addStretch(1)
        header.addWidget(self.closeButton)

        file = QGridLayout(self.fileCard)
        file.setContentsMargins(18, 16, 14, 14)
        file.setHorizontalSpacing(14)
        file.setVerticalSpacing(6)
        file.addWidget(self.iconLabel, 0, 0, 2, 1, Qt.AlignmentFlag.AlignTop)
        file.addWidget(self.nameEdit, 0, 1, 1, 2)
        file.addWidget(self.infoLabel, 1, 1)
        file.addWidget(self.resumableBadge, 1, 2, Qt.AlignmentFlag.AlignRight)
        urlRow = QHBoxLayout()
        urlRow.setSpacing(4)
        urlRow.addWidget(self.urlLabel, 1)
        urlRow.addWidget(self.copyButton)
        file.addLayout(urlRow, 2, 0, 1, 3)
        if self.packCard is not None:
            file.addWidget(self.packCard, 3, 0, 1, 3)
        file.setColumnStretch(1, 1)

        options = QGridLayout(self.optionCard)
        options.setContentsMargins(18, 14, 18, 14)
        options.setHorizontalSpacing(12)
        options.setVerticalSpacing(6)
        options.addWidget(self.folderCaption, 0, 0)
        options.addWidget(self.folderPicker, 0, 1, 1, 2)
        options.addWidget(self.spaceLabel, 1, 1, 1, 2)
        options.setRowMinimumHeight(2, 6)
        options.addWidget(self.connectionCaption, 3, 0)
        options.addWidget(self.connectionSlider, 3, 1)
        options.addWidget(self.connectionBox, 3, 2, Qt.AlignmentFlag.AlignRight)
        options.setColumnStretch(1, 1)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addWidget(self.cancelButton)
        buttons.addStretch(1)
        buttons.addWidget(self.laterButton)
        buttons.addWidget(self.startButton)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(WINDOW_SHADOW + 20, WINDOW_SHADOW + 12, WINDOW_SHADOW + 20, WINDOW_SHADOW + 18)
        layout.setSpacing(12)
        layout.addLayout(header)
        layout.addWidget(self.fileCard)
        layout.addWidget(self.optionCard)
        errorRow = QHBoxLayout()
        errorRow.setSpacing(8)
        errorRow.addWidget(self.errorLabel, 1)
        errorRow.addWidget(self.changeFolderButton)
        layout.addLayout(errorRow)
        layout.addLayout(buttons)

    def _bind(self) -> None:
        self.closeButton.clicked.connect(self.close)
        self.cancelButton.clicked.connect(self.close)
        self.copyButton.clicked.connect(lambda: QApplication.clipboard().setText(self._task.url))
        self.folderPicker.lineEdit.textChanged.connect(self._refreshSpace)
        self.connectionSlider.valueChanged.connect(self.connectionBox.setValue)
        self.connectionBox.valueChanged.connect(self.connectionSlider.setValue)
        self.laterButton.clicked.connect(lambda: self._add(autoStart=False))
        self.startButton.clicked.connect(lambda: self._add(autoStart=True))
        self.nameEdit.returnPressed.connect(lambda: self._add(autoStart=True))
        self.nameEdit.textEdited.connect(self._onNameEdited)
        self.changeFolderButton.clicked.connect(self._onChangeDefaultFolderClicked)
        self.refreshTimer.timeout.connect(self._refreshTask)
        if self.packCard is not None:
            self.packCard.editRequested.connect(self._onEditRequested)
        self.refreshTimer.start()

    def _refreshInfo(self) -> None:
        task = self._task
        parts = [toReadableSize(task.fileSize) if task.fileSize > 0 else self.tr("大小未知")]
        if host := urlparse(task.url).hostname:
            parts.append(host)
        self.infoLabel.setText(" · ".join(parts))

    def _refreshTask(self) -> None:
        task = self._task
        if not self._isNameEdited and self.nameEdit.text() != task.name:
            self.nameEdit.setText(task.name)
            icon = QFileIconProvider().icon(QFileInfo(task.name))
            self.iconLabel.setPixmap(icon.pixmap(48, 48))
            self.setWindowIcon(icon)
        self._refreshInfo()
        self._refreshSpace()

    def _onNameEdited(self) -> None:
        self._isNameEdited = True

    def _onEditRequested(self) -> None:
        from app.view.dialogs.edit_task import DraftEditDialog

        # 遮罩对话框比本窗口宽，借一个覆盖整个屏幕的透明窗口承载
        host = QWidget(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        host.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        host.setGeometry(self.screen().availableGeometry())
        host.show()
        dialog = DraftEditDialog(self._task, self._featureService.optionCards(self._task, host), host)
        dialog.setMaskColor(QColor(0, 0, 0, 90))
        isAccepted = dialog.exec()
        dialog.deleteLater()
        host.deleteLater()
        if isAccepted:
            self.folderPicker.setPath(str(self._task.outputFolder))
            if (count := toSubworkerCount(self._task)) is not None:
                self.connectionBox.setValue(count)
        self.activateWindow()

    def eventFilter(self, obj, e) -> bool:
        # 卡片展开截取片段等控件时会改变高度
        if obj is self.packCard and e.type() == QEvent.Type.Resize:
            QTimer.singleShot(0, self.adjustSize)
        return super().eventFilter(obj, e)

    def _refreshSpace(self) -> None:
        folder = self.folderPicker.path()
        free = toFreeSpace(Path(folder)) if folder else None
        needed = self._task.fileSize
        if free is None:
            self.spaceLabel.setText("")
            return
        if needed > free:
            self.spaceLabel.setText(self.tr("空间不足：需要 {0}，可用 {1}").format(
                toReadableSize(needed), toReadableSize(free)))
            self.spaceLabel.setTextColor(QColor(196, 43, 28), QColor(255, 153, 164))
        else:
            self.spaceLabel.setText(self.tr("可用空间 {0}").format(toReadableSize(free)))
            toMutedStyle(self.spaceLabel)

    def _add(self, autoStart: bool) -> None:
        task = self._task
        folder = self.folderPicker.path()
        if not folder:
            self._showError(self.tr("请选择保存位置"))
            return
        if not Path(folder).is_absolute():
            self._showError(self.tr("请输入完整的文件夹路径"))
            return
        # 添加任务时会自动创建文件夹，路径打错时先让用户确认，免得在意外的位置建出文件夹
        if not Path(folder).exists() and not self._confirmCreateFolder(folder):
            return
        if self._isNameEdited:
            task.setName(self.nameEdit.text().strip() or task.name)
        options = {"outputFolder": Path(folder)}
        if self._canSetConnections:
            options["subworkerCount"] = self.connectionBox.value()
        task.setOptions(options)
        try:
            self._taskService.add(task, autoStart)
        except TaskError as e:
            # 默认文件夹失效（如磁盘已拔出）时，提供直接更换默认文件夹的入口
            self._showError(toLocalizedError(e), canChangeDefaultFolder=Path(folder).is_relative_to(cfg.downloadFolder.value))
            return
        addRecentFolder(folder)
        self.close()

    def _confirmCreateFolder(self, folder: str) -> bool:
        # 遮罩式对话框会盖住半透明的阴影边距，改用独立的对话框窗口
        dialog = Dialog(self.tr("文件夹不存在"), self.tr("{0}\n\n是否新建这个文件夹？").format(folder), self)
        dialog.setTitleBarVisible(False)
        dialog.yesButton.setText(self.tr("新建文件夹"))
        dialog.cancelButton.setText(self.tr("取消"))
        isAccepted = bool(dialog.exec())
        dialog.deleteLater()
        return isAccepted

    def _onChangeDefaultFolderClicked(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, self.tr("选择默认下载文件夹"), str(Path.home()))
        if not folder:
            return
        cfg.set(cfg.downloadFolder, folder)
        addRecentFolder(folder)
        self.folderPicker.setPath(folder)
        self.errorLabel.hide()
        self.changeFolderButton.hide()
        self.adjustSize()

    def _showError(self, text: str, canChangeDefaultFolder: bool = False) -> None:
        self.errorLabel.setText(text)
        self.errorLabel.show()
        self.changeFolderButton.setVisible(canChangeDefaultFolder)
        self.adjustSize()

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.urlLabel.setText(self.urlLabel.fontMetrics().elidedText(
            self._task.url, Qt.TextElideMode.ElideMiddle, max(self.urlLabel.width(), 400)))
        if not self._isPositioned:
            self._isPositioned = True
            screen = QGuiApplication.screenAt(QCursor.pos()) or self.screen()
            self.adjustSize()
            self.move(screen.availableGeometry().center() - self.rect().center())
        self.nameEdit.setFocus()
        # 只选中主文件名，改名时不会误删扩展名；光标放在开头，长文件名从头显示
        stemLength = len(Path(self.nameEdit.text()).stem)
        self.nameEdit.setSelection(stemLength, -stemLength)

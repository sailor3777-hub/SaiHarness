"""The Time view of the middle panel (the Chats / Time selector in the left panel switches to it).

For now a stub: the feature itself is still to be made.
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

STUB_TEXT = "Coming soon"


class TimeView(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        self.title = QLabel("Time")
        self.title.setObjectName("title")
        self.stub = QLabel(STUB_TEXT)
        self.stub.setObjectName("status")
        self.stub.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.title)
        layout.addWidget(self.stub, 1)

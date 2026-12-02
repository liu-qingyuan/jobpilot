"""Stops that a delivery caller can report to the user."""


class DeliveryStopped(Exception):
    pass


class ResumeLibraryFull(DeliveryStopped):
    def __init__(self):
        super().__init__("JobsDB 简历库已达上限，需先删除或替换平台简历")


class FileChooserTimedOut(DeliveryStopped):
    pass

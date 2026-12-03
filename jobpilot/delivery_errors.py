"""Stops that a delivery caller can report to the user."""


_EXTERNAL_ATS_PREFIX = "外部 ATS："


def external_ats_host(reason):
    if reason and reason.startswith(_EXTERNAL_ATS_PREFIX):
        host = reason.removeprefix(_EXTERNAL_ATS_PREFIX).partition("。")[0]
        if host and host != "None":
            return host


class DeliveryStopped(Exception):
    pass


class ExternalATS(DeliveryStopped):
    def __init__(self, host, url):
        super().__init__(f"{_EXTERNAL_ATS_PREFIX}{host}")
        self.host = host
        self.url = url


class ResumeLibraryFull(DeliveryStopped):
    def __init__(self):
        super().__init__("JobsDB 简历库已达上限，需先删除或替换平台简历")


class FileChooserTimedOut(DeliveryStopped):
    pass

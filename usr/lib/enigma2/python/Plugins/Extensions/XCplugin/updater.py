# -*- coding: utf-8 -*-
# XC Forever - popup for new versions and online update
# GitHub: OwnerPlugins/xc_plugin_forever
from __future__ import print_function

import ssl
from os import makedirs, remove, rename
from os.path import dirname, exists, isdir, join
from re import M, findall, search
from shutil import copyfileobj, rmtree
from tempfile import mkdtemp
from threading import Thread
from time import time

try:
    from urllib.request import urlopen, Request
except ImportError:
    from urllib2 import urlopen, Request

from twisted.internet import reactor
from Components.config import config, configfile, ConfigInteger, ConfigSubsection, ConfigYesNo
from Screens.MessageBox import MessageBox
from Screens.Standby import TryQuitMainloop
from Tools import Notifications

from . import _, __version__

PLUGIN_NAME = "XC Forever"
PLUGIN_DIR = dirname(__file__)
ARCHIVE_DIR = "/usr/lib/enigma2/python/Plugins/Extensions/XCplugin/"
RAW_URL = "https://raw.githubusercontent.com/OwnerPlugins/xc_plugin_forever/main"
VERSION_URL = RAW_URL + ARCHIVE_DIR + "__init__.py"
CHANGELOG_URL = RAW_URL + "/installer.sh"
ARCHIVE_URL = "https://github.com/OwnerPlugins/xc_plugin_forever/archive/refs/heads/main.tar.gz"
# user data: an update never overwrites these files
KEEP = ("cfg/filterlist.txt",)
DAY = 86400

config.plugins.xcplugin_update = ConfigSubsection()
settings = config.plugins.xcplugin_update
settings.notify = ConfigYesNo(default=True)
settings.lastcheck = ConfigInteger(default=0, limits=(0, 9999999999))


def _open(url, timeout=15):
    req = Request(url, headers={"User-Agent": "Enigma2-Updater"})
    try:
        return urlopen(req, timeout=timeout)
    except Exception:
        # old images without valid certificates
        ctx = ssl._create_unverified_context()
        return urlopen(req, timeout=timeout, context=ctx)


def _read(url):
    return _open(url).read().decode("utf-8", "ignore")


def versionTuple(version):
    parts = [int(p) for p in findall(r"\d+", str(version))]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def parseVersion(text):
    found = search(
        r"^(?:__version__|currversion)\s*=\s*['\"]([0-9][0-9.]*)['\"]",
        text,
        M)
    if not found:
        raise Exception("version not found")
    return found.group(1)


def parseChangelog(text):
    found = search(r"^changelog=(['\"])(.*?)\1\s*$", text, M)
    return found.group(2).replace("\\n", "\n").strip() if found else ""


def installArchive(path, target=PLUGIN_DIR):
    """Unpack the plugin folder of the GitHub archive over the installed one"""
    import tarfile
    count = 0
    tar = tarfile.open(path, "r:gz")
    try:
        files = []
        for member in tar.getmembers():
            pos = member.name.find(ARCHIVE_DIR)
            if pos < 0 or not member.isfile():
                continue
            rel = member.name[pos + len(ARCHIVE_DIR):]
            if rel and ".." not in rel.split("/"):
                files.append((rel, member))
        names = [rel for rel, member in files]
        if "plugin.py" not in names or "__init__.py" not in names:
            raise Exception("plugin files not found in the archive")
        for rel, member in files:
            dest = join(target, rel)
            if rel in KEEP and exists(dest):
                continue
            folder = dirname(dest)
            if not isdir(folder):
                makedirs(folder)
            # write beside, then replace: never a half written file
            temp = dest + ".new"
            with open(temp, "wb") as out:
                copyfileobj(tar.extractfile(member), out)
            rename(temp, dest)
            if dest.endswith(".py") and exists(dest + "c"):
                remove(dest + "c")
            count += 1
    finally:
        tar.close()
    return count


class UpdateNotifier(object):
    """Silent check once a day when the plugin opens, popup for a new version.

    In the main screen: self.onLayoutFinish.append(UpdateNotifier(self).start)
    """

    def __init__(self, screen):
        self.screen = screen
        self.session = screen.session
        self.closed = False
        self.manual = False
        self.remote = None
        self.changelog = ""
        screen.onClose.append(self._screenClosed)

    def _screenClosed(self):
        self.closed = True

    def _thread(self, function):
        thread = Thread(target=function)
        thread.daemon = True
        thread.start()

    def start(self):
        """Automatic check: nothing on screen without network or news"""
        passed = int(time()) - settings.lastcheck.value
        if settings.notify.value and not 0 <= passed < DAY:
            self.manual = False
            self._thread(self._check)

    def check(self):
        """Check asked by the user: every result is shown"""
        self.manual = True
        self._thread(self._check)

    # ---- version check (thread) ----
    def _check(self):
        remote, changelog, err = None, "", None
        try:
            remote = parseVersion(_read(VERSION_URL))
            if versionTuple(remote) > versionTuple(__version__):
                try:
                    changelog = parseChangelog(_read(CHANGELOG_URL))
                except Exception:
                    pass
        except Exception as e:
            err = str(e)
        reactor.callFromThread(self._checked, remote, changelog, err)

    def _checked(self, remote, changelog, err):
        if err:
            print("[%s] update check failed: %s" % (PLUGIN_NAME, err))
            if self.manual:
                self._show(_("Update check failed:\n%s") % err,
                           MessageBox.TYPE_ERROR)
            return
        self.remote = remote
        self.changelog = changelog
        if versionTuple(remote) > versionTuple(__version__):
            self._question()
            return
        self._mark()
        if self.manual:
            self._show(_("You already have the latest version (%s).") %
                       __version__, MessageBox.TYPE_INFO)

    def _mark(self):
        settings.lastcheck.value = int(time())
        settings.lastcheck.save()
        configfile.save()

    # ---- messages: only over the main screen, never over a player ----
    def _inFront(self):
        return not self.closed and self.session.current_dialog is self.screen \
            and getattr(self.screen, "execing", False)

    def _show(self, text, kind):
        if self._inFront():
            self.session.open(MessageBox, text, kind, timeout=10)

    def _question(self, tries=0):
        if self.closed:
            return
        if not self._inFront():
            if tries < 30:      # one minute, then at the next opening
                reactor.callLater(2, self._question, tries + 1)
            return
        self._mark()
        text = "%s\n\n" % PLUGIN_NAME
        text += _("New version %s available (installed: %s).") % (
            self.remote, __version__)
        if self.changelog:
            text += "\n\n" + self.changelog[:400]
        text += "\n\n" + _("Install now?")
        # default No: OK pressed by chance must not start an update
        self.session.openWithCallback(
            self._answer, MessageBox, text, MessageBox.TYPE_YESNO,
            default=self.manual)

    # ---- download and install (thread) ----
    def _answer(self, answer=False):
        if answer:
            self._thread(self._download)

    def _download(self):
        err, folder = None, None
        try:
            folder = mkdtemp(prefix="e2update")
            path = join(folder, "main.tar.gz")
            source = _open(ARCHIVE_URL, 60)
            with open(path, "wb") as out:
                copyfileobj(source, out)
            count = installArchive(path)
            print("[%s] updated to %s, %d files" % (
                PLUGIN_NAME, self.remote, count))
        except Exception as e:
            err = str(e)
            print("[%s] update failed: %s" % (PLUGIN_NAME, err))
        finally:
            if folder:
                rmtree(folder, ignore_errors=True)
        reactor.callFromThread(self._installed, err)

    def _installed(self, err, tries=0):
        if not self.closed and not self._inFront() and tries < 900:
            reactor.callLater(2, self._installed, err, tries + 1)
            return
        if err:
            args = (MessageBox, "%s\n\n" % PLUGIN_NAME +
                    _("Update failed:\n%s") % err, MessageBox.TYPE_ERROR)
            callback = None
        else:
            args = (MessageBox, "%s\n\n" % PLUGIN_NAME +
                    _("Updated to version %s.\nRestart GUI now?") %
                    self.remote, MessageBox.TYPE_YESNO)
            callback = self._restart
        if self._inFront():
            if callback:
                self.session.openWithCallback(callback, *args)
            else:
                self.session.open(*args)
        elif callback:
            Notifications.AddNotificationWithCallback(callback, *args)
        else:
            Notifications.AddNotification(*args)

    def _restart(self, answer=False):
        if answer:
            self.session.open(TryQuitMainloop, 3)

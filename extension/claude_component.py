"""UNO entry points for the Claude extension: the claudelo: command handler
(menu items and shortcuts) and the sidebar panel factory."""

import traceback

import unohelper
from com.sun.star.frame import XDispatch, XDispatchProvider
from com.sun.star.lang import XInitialization, XServiceInfo
from com.sun.star.ui import XUIElementFactory

from claudelo import core

HANDLER = "local.claudelo.Handler"
PANEL_FACTORY = "local.claudelo.PanelFactory"
PROTOCOL = "claudelo:"


class Handler(unohelper.Base, XDispatchProvider, XDispatch, XInitialization, XServiceInfo):
    def __init__(self, ctx, *args):
        self.ctx = ctx
        self.frame = None

    # XInitialization: LibreOffice passes the frame this handler serves
    def initialize(self, args):
        if args:
            self.frame = args[0]

    # XDispatchProvider
    def queryDispatch(self, url, target, flags):
        return self if url.Protocol == PROTOCOL else None

    def queryDispatches(self, requests):
        return tuple(self.queryDispatch(r.FeatureURL, r.FrameName, r.SearchFlags) for r in requests)

    # XDispatch
    def dispatch(self, url, args):
        try:
            if url.Path == "ask":
                from claudelo import ask
                ask.ask(self.ctx, self.frame)
            elif url.Path == "window":
                from claudelo import chatserver
                chatserver.open_window(self.ctx)
            elif url.Path == "panel":
                helper = self.ctx.ServiceManager.createInstanceWithContext(
                    "com.sun.star.frame.DispatchHelper", self.ctx)
                helper.executeDispatch(self.frame, ".uno:SidebarDeck.ClaudeDeck", "", 0, ())
        except Exception:
            core.log("dispatch " + url.Complete + ": " + traceback.format_exc())
            try:
                from claudelo import ui
                ui.message(self.ctx, self.frame, "Claude", traceback.format_exc(limit=3), error=True)
            except Exception:
                pass

    def addStatusListener(self, listener, url):
        pass

    def removeStatusListener(self, listener, url):
        pass

    # XServiceInfo
    def getImplementationName(self):
        return HANDLER

    def supportsService(self, name):
        return name == "com.sun.star.frame.ProtocolHandler"

    def getSupportedServiceNames(self):
        return ("com.sun.star.frame.ProtocolHandler",)


class PanelFactory(unohelper.Base, XUIElementFactory, XServiceInfo):
    """Creates the Claude chat panel when the sidebar asks for it."""

    def __init__(self, ctx, *args):
        self.ctx = ctx

    def createUIElement(self, url, args):
        try:
            from claudelo import panel
            return panel.create(self.ctx, url, args)
        except Exception:
            core.log("createUIElement: " + traceback.format_exc())
            raise

    def getImplementationName(self):
        return PANEL_FACTORY

    def supportsService(self, name):
        return name == "com.sun.star.ui.UIElementFactory"

    def getSupportedServiceNames(self):
        return ("com.sun.star.ui.UIElementFactory",)


g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(Handler, HANDLER, ("com.sun.star.frame.ProtocolHandler",))
g_ImplementationHelper.addImplementation(PanelFactory, PANEL_FACTORY, ("com.sun.star.ui.UIElementFactory",))

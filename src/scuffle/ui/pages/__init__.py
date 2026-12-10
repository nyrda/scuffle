"""The pages shown beside the client list, one module for each."""
from . import sign_in
from .client import ClientPage
from .folder import FolderPage
from .importing import ImportPage
from .move import MovePage
from .queue import QueuePage
from .settings import SettingsPage
from .sign_in import SignInPage
from .uninstall import UninstallPage

__all__ = ['ClientPage', 'FolderPage', 'ImportPage', 'MovePage', 'QueuePage', 'SettingsPage', 'SignInPage',
           'UninstallPage', 'sign_in']

"""Domain ports: consumer-facing protocols implemented by adapters/services.py.

Application code (automation, examples, tests) depends on these protocols, never
on concrete service classes. Any object satisfying a protocol structurally can
stand in for the real implementation.
"""
from .catalog import CatalogPort, CollectionPort
from .chats import AutoResponsesPort, ChatsPort, MessagesPort
from .deals import DealsPort, TemplatesPort
from .events import EventsPort
from .finance import CardsPort, FinancePort, PayoutsPort, TransactionsPort
from .items import ItemsPort
from .profile import ProfilePort, UsersPort
from .reviews import ReviewsPort

__all__ = [
    "CatalogPort", "CollectionPort", "AutoResponsesPort", "ChatsPort", "MessagesPort",
    "DealsPort", "TemplatesPort", "EventsPort",
    "CardsPort", "FinancePort", "PayoutsPort", "TransactionsPort",
    "ItemsPort", "ProfilePort", "UsersPort", "ReviewsPort",
]

"""Compatibility shim for download_emoji_groups.py.

The installed Pyrogram build's bundled raw schema predates Telegram API
layer 179, so it's missing three things that were only added in that layer:

  - the `messages.getEmojiStickerGroups` RPC function
  - the `emojiGroupGreeting` type
  - the `emojiGroupPremium` type

(`messages.getEmojiGroups`, `getEmojiStatusGroups`,
`getEmojiProfilePhotoGroups` and the plain `emojiGroup` type are older and
already present in Pyrogram, which is why download_emoji_groups.py imports
those directly from `pyrogram.raw`.)

Rather than patch Pyrogram's installed package, we hand-define these three
as proper TLObject subclasses, hand-written in the same style Pyrogram's own
code generator produces, and download_emoji_groups.py registers the two
response types into Pyrogram's global constructor registry
(`pyrogram.raw.all.objects`) before invoking the call, so incoming
`emojiGroupGreeting` / `emojiGroupPremium` values deserialize correctly.

Constructor ids/layouts below are taken verbatim from Telegram's published
TL schema (core.telegram.org/type/EmojiGroup,
core.telegram.org/method/messages.getEmojiStickerGroups):

    emojiGroup#7a9abda9 title:string icon_emoji_id:long emoticons:Vector<string> = EmojiGroup;
    emojiGroupGreeting#80d26cc7 title:string icon_emoji_id:long emoticons:Vector<string> = EmojiGroup;
    emojiGroupPremium#93bcf34 title:string icon_emoji_id:long = EmojiGroup;

    messages.getEmojiStickerGroups#1dd840f5 hash:int = messages.EmojiGroups;
"""
from __future__ import annotations

from io import BytesIO
from typing import Any, List

from pyrogram.raw.core import TLObject
from pyrogram.raw.core.primitives import Int, Long, String, Vector


class GetEmojiStickerGroupsCompat(TLObject):
    """functions.messages.getEmojiStickerGroups#1dd840f5 hash:int = messages.EmojiGroups;"""

    __slots__: List[str] = ["hash"]

    ID = 0x1dd840f5
    QUALNAME = "functions.messages.GetEmojiStickerGroups"

    def __init__(self, *, hash: int) -> None:
        self.hash = hash

    @classmethod
    def tlid(cls) -> int:
        return cls.ID

    @staticmethod
    def read(b: BytesIO, *args: Any) -> "GetEmojiStickerGroupsCompat":
        hash_ = Int.read(b)
        return GetEmojiStickerGroupsCompat(hash=hash_)

    def write(self, *args: Any) -> bytes:
        b = BytesIO()
        b.write(Int(self.ID, False))
        b.write(Int(self.hash))
        return b.getvalue()


class EmojiGroupGreetingCompat(TLObject):
    """emojiGroupGreeting#80d26cc7 title:string icon_emoji_id:long emoticons:Vector<string> = EmojiGroup;"""

    __slots__: List[str] = ["title", "icon_emoji_id", "emoticons"]

    ID = 0x80d26cc7
    QUALNAME = "types.EmojiGroupGreeting"

    def __init__(self, *, title: str, icon_emoji_id: int, emoticons: List[str]) -> None:
        self.title = title
        self.icon_emoji_id = icon_emoji_id
        self.emoticons = emoticons

    @classmethod
    def tlid(cls) -> int:
        return cls.ID

    @staticmethod
    def read(b: BytesIO, *args: Any) -> "EmojiGroupGreetingCompat":
        title = String.read(b)
        icon_emoji_id = Long.read(b)
        emoticons = TLObject.read(b, String)
        return EmojiGroupGreetingCompat(title=title, icon_emoji_id=icon_emoji_id, emoticons=emoticons)

    def write(self, *args: Any) -> bytes:
        b = BytesIO()
        b.write(Int(self.ID, False))
        b.write(String(self.title))
        b.write(Long(self.icon_emoji_id))
        b.write(Vector(self.emoticons, String))
        return b.getvalue()


class EmojiGroupPremiumCompat(TLObject):
    """emojiGroupPremium#93bcf34 title:string icon_emoji_id:long = EmojiGroup;"""

    __slots__: List[str] = ["title", "icon_emoji_id"]

    ID = 0x093bcf34
    QUALNAME = "types.EmojiGroupPremium"

    def __init__(self, *, title: str, icon_emoji_id: int) -> None:
        self.title = title
        self.icon_emoji_id = icon_emoji_id

    @classmethod
    def tlid(cls) -> int:
        return cls.ID

    @staticmethod
    def read(b: BytesIO, *args: Any) -> "EmojiGroupPremiumCompat":
        title = String.read(b)
        icon_emoji_id = Long.read(b)
        return EmojiGroupPremiumCompat(title=title, icon_emoji_id=icon_emoji_id)

    def write(self, *args: Any) -> bytes:
        b = BytesIO()
        b.write(Int(self.ID, False))
        b.write(String(self.title))
        b.write(Long(self.icon_emoji_id))
        return b.getvalue()

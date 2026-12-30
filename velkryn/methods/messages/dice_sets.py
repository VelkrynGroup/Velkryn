"""Emoji games (dice, darts, basketball, football, bowling, slot machine).

The client draws a game from the set it loads by `inputStickerSetDice(emoticon)`; the frames of that set are the
possible outcomes.  Rules enforced by the server:
  * every game emoji has its own set (football1 / football2 = the two spellings of the football emoji);
  * the frames are NOT ordinary stickers: not in the user's sticker lists, search, recent, faved, not installable and
    not sendable via inputMediaDocument (otherwise a user could pick the outcome) - see sticker_db.dice_set_ids();
  * the outcome is rolled by the server for inputMediaDice (__main__.py), the client only plays the animation.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from loguru import logger

import velkryn.methods.db.sticker_db as sdb

DICE_DIRS = {"dice_die", "dice_target", "dice_basketball", "dice_football1", "dice_football2",
             "dice_slotmachine", "dice_bowling"}


def ensure_dice_sets(data_dir: Path) -> None:
    """Server start: import the game sets found in <data_dir>/stickersets (tools/download/stickerset.py) when they
    are missing, bind every game emoji to its set, and report the emoji that still have no set (the client then shows
    a plain emoji instead of the animation).  VELKRYN_NO_DICE_AUTOIMPORT=1 switches the import off."""
    try:
        if os.environ.get("VELKRYN_NO_DICE_AUTOIMPORT") != "1" and (data_dir / "stickersets").is_dir():
            root = Path(__file__).resolve().parents[3]
            if str(root) not in sys.path:
                sys.path.insert(0, str(root))
            from tools import import_downloaded_assets as ida          # namespace package: tools/ has no __init__
            ida.import_stickersets(data_dir, only=DICE_DIRS)
        missing = []
        for emo in sdb.DICE_EMOJIS:
            if sdb.dice_ready_set(emo) is None:      # absent OR too short for the client (slots need 21 frames)
                missing.append(emo)
        sdb._DICE_CACHE["t"] = 0.0
        sdb._SYS_CACHE["t"] = 0.0
        if missing:
            logger.warning(f"[dice] no sticker set for {missing}: run tools/download/stickerset.py and "
                           f"tools/import_downloaded_assets.py --only stickersets (games show as a plain emoji)")
        else:
            logger.info(f"[dice] game sets ready: {len(sdb.dice_set_ids())} set(s)")
    except Exception as e:                      # never keep the server from starting
        logger.warning(f"dice sets auto-import failed: {e}")

"""
Telegram event handlers:
  - handle_message  : text + ảnh + file + audio + video + sticker + voice
  - handle_callback : inline-button presses (follow-up + model selection)

Nâng cấp:
  [CTX] Đọc TẤT CẢ tin nhắn trong group (kể cả người khác) làm context.
        Chỉ trigger AI khi: private chat / reply bot / mention / owner.
  [FILE] Hỗ trợ nhận dạng và lưu context cho document/audio/video/sticker.
  [EDIT] tg_edit_message tự fallback sang edit_message_caption cho media msg.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time as _time
from typing import Optional

from telegram import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from datetime import datetime, timedelta, timezone
import state
from state import FeedEntry
import utils
import file_process
from agent import build_system_prompt, generate_followup, run_agent
from i18n import t
import config
import bot_identity
from config import DEFAULT_LANG
from config import (
    ENABLE_FOLLOWUP,
    ENABLE_PLUGINS,
    FOLLOWUP_COUNT,
    MESSAGE_MERGE_DELAY,
    MODELS,
    OWNER_ID,
)
from tools_telegram import TelegramContext, TOOL_STATUS, tool_status_text
import group_context
import monitor_proxy

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────
# Follow-up question cache
# ─────────────────────────────────────────────────────────────
_fq_cache:  dict[str, list[str]] = {}
_fq_expiry: dict[str, float]     = {}
_FQ_TTL = 7200


def _fq_store(questions: list[str]) -> str:
    key = hashlib.md5(f"{_time.monotonic()}".encode()).hexdigest()[:10]
    _fq_cache[key]  = questions
    _fq_expiry[key] = _time.monotonic() + _FQ_TTL
    now = _time.monotonic()
    for k in [k for k, t in _fq_expiry.items() if now > t]:
        _fq_cache.pop(k, None)
        _fq_expiry.pop(k, None)
    return key


def _fq_get(key: str, idx: int) -> str | None:
    qs = _fq_cache.get(key)
    if qs is None or idx >= len(qs):
        return None
    return qs[idx]


# ─────────────────────────────────────────────────────────────
# Model label map
# ─────────────────────────────────────────────────────────────
_MODEL_LABELS: dict[str, str] = {
    "gemini-4-hydrogen":                   "4 Hydrogen 💧",
    "gemini-3.8-flash":                    "3.8 Flash 🌐",
    "gemini-3.7-flash":                    "3.7 Flash ⚜️",
    "gemini-3.6-flash":                    "3.6 Flash 🔰",
    "gemini-3.5-flash-lite":               "3.5 Flash Lite 💠",
    "gemini-3.1-flash-lite":               "3.1 Flash Lite ⚡",
    "gemini-3.5-flash":                    "3.5 Flash 🌟",
    "gemini-3-flash-preview":              "3 Flash Preview 💥",
    "gemini-2.5-flash":                    "2.5 Flash 🚀"
}


# ─────────────────────────────────────────────────────────────
# Message text extractor  (text / photo / document / audio / video / sticker)
# ─────────────────────────────────────────────────────────────

def _extract_text(msg: Message, bot_username: str) -> Optional[str]:
    """
    Lấy nội dung text từ mọi loại tin nhắn.
    Trả về None nếu không xử lý được.
    """
    mention = f"@{bot_username}"

    if msg.text:
        return msg.text.replace(mention, "").strip() or None

    caption = (msg.caption or "").replace(mention, "").strip()

    if msg.photo:
        photo = msg.photo[-1]
        base = f"[📸 ảnh — file_id: {photo.file_id}]"
        return f"{caption}\n{base}" if caption else base

    if msg.document:
        d    = msg.document
        name = d.file_name or "file"
        base = f"[📎 file: {name} ({_fmt_size(d.file_size)}) — file_id: {d.file_id}]"
        return f"{caption}\n{base}" if caption else base

    if msg.audio:
        a    = msg.audio
        name = a.file_name or a.title or "audio"
        base = f"[🎵 audio: {name} ({_fmt_size(a.file_size)}) — file_id: {a.file_id}]"
        return f"{caption}\n{base}" if caption else base

    if msg.video:
        v    = msg.video
        name = v.file_name or "video"
        base = f"[🎬 video: {name} ({_fmt_size(v.file_size)}) — file_id: {v.file_id}]"
        return f"{caption}\n{base}" if caption else base

    if msg.voice:
        base = f"[🎤 voice message ({_fmt_size(msg.voice.file_size)}) — file_id: {msg.voice.file_id}]"
        return base

    if msg.video_note:
        base = f"[📹 video note — file_id: {msg.video_note.file_id}]"
        return base

    if msg.sticker:
        s    = msg.sticker
        emoji = s.emoji or ""
        base  = f"[🎭 sticker {emoji} — file_id: {s.file_id}]"
        return base

    if msg.animation:
        base = f"[🎬 GIF/animation — file_id: {msg.animation.file_id}]"
        return f"{caption}\n{base}" if caption else base

    return None


# ─────────────────────────────────────────────────────────────
# Tải nội dung THẬT của file đính kèm (nếu có) cho Gemini
# ─────────────────────────────────────────────────────────────
async def _extract_media(msg: Message, bot, lang: str = "en") -> tuple[list[dict], Optional[str]]:
    """
    Tải file thật (photo/document/audio/video/voice/animation) về /tmp và
    chuẩn bị nội dung cho Gemini:
      • ảnh/audio/video/pdf → inlineData part (trả trong media_parts)
      • docx/xlsx/pptx/text → trích xuất text (trả trong extra_text, để nối
        vào prompt)
    Nếu file không tải được / không hỗ trợ / quá lớn → trả về ([], None),
    dòng metadata cũ trong `text` (từ _extract_text) vẫn còn nên agent
    không mất hoàn toàn context.
    """
    media_parts: list[dict] = []
    extra_texts: list[str]  = []

    async def _handle(file_id: str, filename: str, tg_mime: Optional[str], size: Optional[int]):
        try:
            result = await file_process.process_incoming_file(
                bot, file_id, filename, tg_mime, size, lang,
            )
        except Exception as e:
            logger.warning("[_extract_media] process_incoming_file lỗi (%s): %s", filename, e)
            return
        if result.media_part:
            media_parts.append(result.media_part)
        if result.extra_text:
            header = t("file.content_header", lang, filename=filename)
            extra_texts.append(f"{header}\n{result.extra_text}")

    if msg.photo:
        photo = msg.photo[-1]
        await _handle(photo.file_id, "photo.jpg", "image/jpeg", photo.file_size)
    elif msg.document:
        d = msg.document
        await _handle(d.file_id, d.file_name or "file", d.mime_type, d.file_size)
    elif msg.audio:
        a    = msg.audio
        name = a.file_name or f"{a.title or 'audio'}.mp3"
        await _handle(a.file_id, name, a.mime_type, a.file_size)
    elif msg.video:
        v    = msg.video
        name = v.file_name or "video.mp4"
        await _handle(v.file_id, name, v.mime_type, v.file_size)
    elif msg.voice:
        vo = msg.voice
        await _handle(vo.file_id, "voice.ogg", vo.mime_type or "audio/ogg", vo.file_size)
    elif msg.video_note:
        vn = msg.video_note
        await _handle(vn.file_id, "video_note.mp4", "video/mp4", vn.file_size)
    elif msg.animation:
        an   = msg.animation
        name = an.file_name or "animation.mp4"
        await _handle(an.file_id, name, an.mime_type or "video/mp4", an.file_size)

    extra_text = "\n\n".join(extra_texts) if extra_texts else None
    return media_parts, extra_text


def _fmt_size(size_bytes: Optional[int]) -> str:
    if not size_bytes:
        return "?"
    if size_bytes < 1024:
        return f"{size_bytes}B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes // 1024}KB"
    return f"{size_bytes // 1024 // 1024}MB"


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────

def _make_tg_ctx(bot, chat_id, user_id, message_id, thread_id,
                 chat_title, user_name, lang: str = "en") -> TelegramContext:
    return TelegramContext(
        bot        = bot,
        chat_id    = chat_id,
        user_id    = user_id,
        message_id = message_id,
        thread_id  = thread_id,
        chat_title = chat_title,
        user_name  = user_name,
        lang       = lang,
    )


async def _keep_typing(bot, chat_id: int, thread_id: Optional[int]):
    try:
        while True:
            await bot.send_chat_action(chat_id=chat_id, action="typing")
            await asyncio.sleep(4)
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────
# Send chunks (MD→HTML, optional keyboard on last chunk)
# ─────────────────────────────────────────────────────────────

async def _send_chunks(
    bot,
    chat_id:     int,
    text:        str,
    thread_id:   Optional[int],
    reply_to_id: Optional[int],
    keyboard:    Optional[InlineKeyboardMarkup] = None,
) -> list[Message]:
    chunks = utils.split_message(text)
    sent:   list[Message] = []
    for i, chunk in enumerate(chunks):
        kb = keyboard if (i == len(chunks) - 1) else None
        html_text = utils.md_to_html(chunk)
        try:
            msg = await bot.send_message(
                chat_id             = chat_id,
                text                = html_text,
                parse_mode          = "HTML",
                message_thread_id   = thread_id,
                reply_to_message_id = reply_to_id if i == 0 else None,
                reply_markup        = kb,
            )
            sent.append(msg)
        except Exception as e:
            logger.warning("send_chunks: HTML send failed (%s), falling back to plain text", e)
            try:
                msg = await bot.send_message(
                    chat_id             = chat_id,
                    text                = chunk,
                    parse_mode          = None,
                    message_thread_id   = thread_id,
                    reply_to_message_id = reply_to_id if i == 0 else None,
                    reply_markup        = kb,
                )
                sent.append(msg)
            except Exception as e2:
                logger.error("send_chunks fatal error sending message: %s", e2)
    return sent


# ─────────────────────────────────────────────────────────────
# Background follow-up attach
# ─────────────────────────────────────────────────────────────

async def _attach_followup(last_msg: Message, history: list, response: str, lang: str = DEFAULT_LANG):
    try:
        follow_ups = await generate_followup(history, response, FOLLOWUP_COUNT, lang=lang)
        if not follow_ups:
            return
        cache_key = _fq_store(follow_ups)
        keyboard  = InlineKeyboardMarkup([
            [InlineKeyboardButton(
                q[:60] + ("…" if len(q) > 60 else ""),
                callback_data=f"fu:{cache_key}:{i}",
            )]
            for i, q in enumerate(follow_ups)
        ])
        await last_msg.edit_reply_markup(reply_markup=keyboard)
    except Exception as e:
        logger.debug("_attach_followup: %s", e)


# ─────────────────────────────────────────────────────────────
# Core conversation processor
# ─────────────────────────────────────────────────────────────

async def _process(
    bot,
    chat_id:     int,
    user_id:     int,
    message_id:  int,
    thread_id:   Optional[int],
    is_private:  bool,
    chat_title:  str,
    user_name:   str,
    text:        str,
    reply_to_id: Optional[int] = None,
    media_parts: Optional[list[dict]] = None,
    orig_msg:    Optional[Message] = None,
):
    cid         = state.conv_id(chat_id, user_id, thread_id, is_private,
                                state.topic_mode(chat_id))
    cfg         = state.get_cfg(cid)
    lang        = cfg.get("lang", DEFAULT_LANG)
    model_pref  = cfg.get("model")
    use_plugins = cfg.get("plugins", ENABLE_PLUGINS)
    custom_sys  = cfg.get("system_prompt")

    tg_ctx        = _make_tg_ctx(bot, chat_id, user_id, message_id,
                                 thread_id, chat_title, user_name, lang)
    system_prompt = custom_sys or build_system_prompt(tg_ctx, lang=lang)

    # ── Group Context injection ───────────────────────────────
    if not is_private and orig_msg is not None:
        await group_context.ensure_loaded(chat_id)
        bot_uname = bot.username or ""
        group_ctx_block = group_context.build_group_ai_context(orig_msg, chat_id, bot_uname, lang=lang)
        system_prompt += group_ctx_block

    # ── [TAG FIX] Xác định người cần nhắc tới do HỆ THỐNG tính, không phó mặc cho AI ──
    target = None
    if not is_private and orig_msg is not None:
        target = group_context.resolve_ai_target(orig_msg)
        if target:
            system_prompt += group_context.target_prompt_block(target, lang)

    await state.ensure_history(cid)
    history       = state.get_history(cid)

    status_msg: Optional[Message] = None
    try:
        status_msg = await bot.send_message(
            chat_id           = chat_id,
            text              = t("processing", lang),
            message_thread_id = thread_id,
        )
    except Exception:
        pass

    async def status_cb(tool_name: str):
        label = tool_status_text(tool_name, lang)
        if status_msg:
            try:
                await status_msg.edit_text(label)
            except Exception:
                pass

    typing_task = asyncio.create_task(_keep_typing(bot, chat_id, thread_id))

    used_model: Optional[str] = None
    sources: list = []
    try:
        response, used_model = await run_agent(
            tg_ctx           = tg_ctx,
            user_text        = text,
            history          = history,
            system_prompt    = system_prompt,
            model            = model_pref,
            use_plugins      = use_plugins,
            status_cb        = status_cb,
            media_parts      = media_parts,
            thinking_level   = cfg.get("thinking"),
            enable_grounding = cfg.get("grounding"),
            sources_out      = sources,
        )
    except Exception as e:
        logger.error("run_agent error: %s", e, exc_info=True)
        response = t("error.agent", lang)
    finally:
        typing_task.cancel()
        if status_msg:
            try:
                await status_msg.delete()
            except Exception:
                pass

    # [MODEL] run_agent có thể tự fallback sang model khác (429/404) mà
    # owner không biết — ghi lại model THỰC SỰ vừa trả lời để /status và
    # /model hiển thị, thay vì chỉ hiện model đã CHỌN (có thể sai thực tế).
    if used_model:
        state.set_cfg(cid, last_used_model=used_model)

    # [TAG FIX] Hậu xử lý: ép tag đúng @username + reply thẳng vào tin của họ.
    if target:
        if target.get("username"):
            tag = "@" + target["username"]
            if tag.lower() not in response.lower():
                response = f"{tag} {response}"
        if target.get("target_msg_id"):
            reply_to_id = target["target_msg_id"]

    # Nguồn grounding (tùy chọn, /grounding src on)
    if sources and cfg.get("grounding_sources"):
        head = "📎 Nguồn" if lang == "vi" else "📎 Sources"
        lines = [f"{i}. {(x['title'] or x['url'])[:80]} — {x['url']}" for i, x in enumerate(sources[:5], 1)]
        response = response + f"\n\n{head}:\n" + "\n".join(lines)

    # Lưu lịch sử: dùng [Name]: text cho group để nhất quán với push_context
    user_entry = f"[{user_name}]: {text}" if not is_private else text
    state.push(cid, "user",  user_entry)
    state.push(cid, "model", response)

    sent = await _send_chunks(bot, chat_id, response, thread_id, reply_to_id)
    if not is_private and sent:
        for s in sent:
            group_context.record_sent(s, bot.username or "")

    if ENABLE_FOLLOWUP and sent:
        asyncio.create_task(
            _attach_followup(sent[-1], state.get_history(cid), response, lang=lang)
        )


# ─────────────────────────────────────────────────────────────
# Message accumulation + delayed dispatch
# ─────────────────────────────────────────────────────────────

async def _delayed_dispatch(
    bot, accu_key, chat_id, user_id, message_id,
    thread_id, is_private, chat_title, user_name, reply_to_id,
    orig_msg: Optional[Message] = None,
):
    try:
        await asyncio.sleep(MESSAGE_MERGE_DELAY)
        msgs  = state.pending_texts.pop(accu_key, [])
        media = state.pending_media.pop(accu_key, [])
        if not msgs:
            return
        merged = utils.merge(msgs)
        await _process(bot, chat_id, user_id, message_id, thread_id,
                       is_private, chat_title, user_name, merged, reply_to_id,
                       media_parts=media, orig_msg=orig_msg)
    finally:
        # Only drop our own task reference — a newer message may have
        # already replaced it with a fresh task in state.pending_tasks.
        if state.pending_tasks.get(accu_key) is asyncio.current_task():
            state.pending_tasks.pop(accu_key, None)


def _build_accu_key(chat_id: int, user_id: int, thread_id: Optional[int]) -> str:
    return f"{chat_id}:{user_id}:{thread_id or 0}"


# ─────────────────────────────────────────────────────────────
# Main message handler
# Hỗ trợ: text, photo, document, audio, video, voice, sticker, animation
# ─────────────────────────────────────────────────────────────

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return

    user = update.effective_user
    chat = update.effective_chat
    if not user:
        return

    # ── [DIRECTORY] Học id/username của mọi user bot thấy được ─
    # (kể cả người không phải owner) để sau này @username có thể
    # tự resolve ra user_id khi ban/mute/warn/... mà không cần ID số.
    state.remember_user(user.id, user.username, user.full_name or "")
    if msg.reply_to_message and msg.reply_to_message.from_user:
        ru = msg.reply_to_message.from_user
        state.remember_user(ru.id, ru.username, ru.full_name or "")
    for ent in list(msg.entities or ()) + list(msg.caption_entities or ()):
        eu = getattr(ent, "user", None)
        if eu is not None:
            state.remember_user(eu.id, eu.username, eu.full_name or "")
    for nm in (msg.new_chat_members or []):
        state.remember_user(nm.id, nm.username, nm.full_name or "")
    if msg.left_chat_member:
        lm = msg.left_chat_member
        state.remember_user(lm.id, lm.username, lm.full_name or "")
    if msg.pinned_message and msg.pinned_message.from_user:
        pu = msg.pinned_message.from_user
        state.remember_user(pu.id, pu.username, pu.full_name or "")

    bot_username = context.bot.username
    is_private   = chat.type == ChatType.PRIVATE
    is_owner     = (user.id == OWNER_ID)

    # ── [GROUP CONTEXT] Ghi nhận mọi tin trong nhóm ───────────
    if not is_private:
        await group_context.record_incoming(msg)

    # ── [MONITOR] Đẩy tin nhắn nhóm ra DM nếu bật Monitor ──────
    if not is_private and not is_owner:
        state._fire(monitor_proxy.push_group_monitor(
            context.bot, msg, edited=update.edited_message is not None))

    # ── [PROXY] Xử lý chuyển tiếp hai chiều nếu bật Proxy trong DM ──
    if is_private and is_owner:
        _is_feed_reply = (
            msg.reply_to_message is not None
            and state.feed_reply_peek(chat.id, msg.reply_to_message.message_id)
        )
        if not _is_feed_reply and await monitor_proxy.handle_proxy_relay(context.bot, msg):
            return

    # ── Xác định xem có trigger AI không ──────────────────────
    is_reply_to_bot = (
        msg.reply_to_message is not None
        and msg.reply_to_message.from_user is not None
        and msg.reply_to_message.from_user.id == context.bot.id
    )
    raw_text     = msg.text or msg.caption or ""
    is_mentioned = f"@{bot_username}" in raw_text

    # ── Auth: chỉ owner mới được interact ───────────────────────
    # Người khác → chỉ lưu context (nếu bật), không bao giờ reply
    if not is_owner:
        text = _extract_text(msg, bot_username)
        if text is not None and not is_private and config.GROUP_CONTEXT_ENABLED:
            thread_id = getattr(msg, "message_thread_id", None)
            user_name = user.full_name or str(user.id)
            cid = state.conv_id(chat.id, user.id, thread_id, is_private,
                                state.topic_mode(chat.id))
            state.push_context(cid, user_name, text)
            # ── Feed buffer: lưu tất cả tin nhóm để /feed xem lại ─
            username = f"@{user.username}" if user.username else ""
            state.feed_push(FeedEntry(
                chat_id   = chat.id,
                msg_id    = msg.message_id,
                date      = msg.date.replace(tzinfo=timezone.utc) if msg.date.tzinfo is None else msg.date,
                user_id   = user.id,
                user_name = user_name,
                username  = username,
                text      = text,
            ))
        return  # non-owner → dừng, không reply

    # ── Owner: kiểm tra pending feed reply (ForceReply) ───────
    if msg.reply_to_message:
        pending = state.feed_reply_pop(chat.id, msg.reply_to_message.message_id)
        if pending is not None:
            # Compute lang for owner's conversation
            _thread = getattr(msg, "message_thread_id", None)
            _cid    = state.conv_id(chat.id, user.id, _thread, is_private,
                                    state.topic_mode(chat.id))
            _lang   = state.get_lang(_cid)

            reply_text = msg.text or msg.caption or ""
            if reply_text.strip():
                try:
                    await context.bot.send_message(
                        chat_id             = pending["group_chat_id"],
                        text                = reply_text,
                        reply_to_message_id = pending["target_msg_id"],
                    )
                    await msg.reply_text(
                        t("feed.reply.sent", _lang, msg_id=pending["target_msg_id"]),
                        parse_mode = "HTML",
                    )
                except Exception as e:
                    await msg.reply_text(
                        t("feed.reply.fail", _lang, err=e),
                        parse_mode="HTML",
                    )
            else:
                await msg.reply_text(
                    t("feed.reply.empty", _lang),
                    parse_mode="HTML",
                )
            return  # Đã xử lý xong, không qua AI

    # ── Owner: chỉ reply khi ping/reply bot (trong nhóm) ──────
    should_respond = is_private or is_reply_to_bot or is_mentioned

    # ── Lấy nội dung tin nhắn ─────────────────────────────────
    text = _extract_text(msg, bot_username)
    if text is None:
        return

    thread_id   = getattr(msg, "message_thread_id", None)
    user_name   = user.full_name or str(user.id)
    chat_title  = getattr(chat, "title", None) or chat.effective_name or "Chat"

    # ── [CTX] Lưu context tin nhắn owner không trigger ────────
    if not is_private and config.GROUP_CONTEXT_ENABLED and not should_respond:
        cid = state.conv_id(chat.id, user.id, thread_id, is_private,
                            state.topic_mode(chat.id))
        state.push_context(cid, user_name, text)
        return  # Không respond → dừng tại đây

    if not should_respond:
        return

    # ── Thêm nội dung replied-to message làm prefix ───────────
    if msg.reply_to_message:
        rtext = (msg.reply_to_message.text or msg.reply_to_message.caption or "")[:500]
        ru = msg.reply_to_message.from_user
        if ru:
            # Expose the replied-to user's numeric ID (and @username, if set)
            # directly in the text the AI sees — this is what lets "ban/mute/
            # warn this person" work when the caller only replies, without
            # ever having to type an ID or @username themselves. Included
            # even when the replied message has no text (photo/sticker/etc.)
            # so the target is still resolvable.
            who = f"{ru.full_name} (user_id={ru.id}" + (f", @{ru.username}" if ru.username else "") + ")"
            snippet = f': "{rtext}"' if rtext else " (non-text message)"
            text = f'[Reply to {who}{snippet}]\n{text}'

    # ── Bỏ @mention khỏi text ─────────────────────────────────
    text = text.replace(f"@{bot_username}", "").strip()
    if not text:
        return

    # ── [FILE] Tải nội dung thật của file đính kèm (nếu có) cho Gemini ─
    _cid_for_lang = state.conv_id(chat.id, user.id, thread_id, is_private,
                                  state.topic_mode(chat.id))
    lang_for_media = state.get_lang(_cid_for_lang)
    media_parts, extra_text = await _extract_media(msg, context.bot, lang_for_media)
    if extra_text:
        text = f"{text}\n\n{extra_text}"

    reply_to_id = msg.message_id
    accu_key    = _build_accu_key(chat.id, user.id, thread_id)

    state.pending_texts[accu_key].append(text)
    if media_parts:
        state.pending_media[accu_key].extend(media_parts)

    if accu_key in state.pending_tasks:
        state.pending_tasks[accu_key].cancel()

    task = asyncio.create_task(
        _delayed_dispatch(
            context.bot, accu_key,
            chat.id, user.id, msg.message_id,
            thread_id, is_private, chat_title, user_name, reply_to_id,
            orig_msg=msg,
        )
    )
    state.pending_tasks[accu_key] = task


async def handle_edited_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Tin trong NHÓM bị sửa: cập nhật lịch sử + báo Monitor (nếu bật). Không kích hoạt AI."""
    msg = update.edited_message
    if not msg or msg.chat.type == ChatType.PRIVATE:
        return
    user = msg.from_user
    if bot_identity.is_self_user(user):
        return
    await group_context.record_incoming(msg)
    if user and user.id != OWNER_ID:
        state._fire(monitor_proxy.push_group_monitor(context.bot, msg, edited=True))


# ─────────────────────────────────────────────────────────────
# Chat-member handler — học user "im lặng"
# ─────────────────────────────────────────────────────────────
# Telegram gửi update kiểu "chat_member" mỗi khi status của 1 thành viên
# đổi (join / leave / kick / promote / restrict...), kể cả khi người đó
# CHƯA từng gửi tin nhắn nào (nên handle_message không thấy được).
# Đây là nguồn học username→user_id "miễn phí" giúp @username resolve
# được ngay cả với thành viên lurker hoặc admin mới add — không cần họ
# phải chat trước. Yêu cầu: bot phải là admin trong chat để nhận update này.
async def handle_chat_member_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cmu = update.chat_member
    if not cmu:
        return
    u = cmu.new_chat_member.user
    state.remember_user(u.id, u.username, u.full_name or "")
    # Người mời/kick/promote cũng là 1 user thật, tiện thể học luôn.
    actor = cmu.from_user
    if actor:
        state.remember_user(actor.id, actor.username, actor.full_name or "")


# ─────────────────────────────────────────────────────────────
# Callback handler (follow-up buttons + model selection)
# ─────────────────────────────────────────────────────────────

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or update.effective_user.id != OWNER_ID:
        return
    await query.answer()

    data = query.data or ""
    msg  = query.message
    chat = update.effective_chat

    # ── Model selection ───────────────────────────────────────
    if data.startswith("setmodel:"):
        model_name = data[9:]
        if model_name not in MODELS:
            return
        thread_id = getattr(msg, "message_thread_id", None)
        is_priv   = chat.type == ChatType.PRIVATE
        cid       = state.conv_id(chat.id, OWNER_ID, thread_id, is_priv,
                                  state.topic_mode(chat.id))
        state.set_cfg(cid, model=model_name, last_used_model=None)
        _lang = state.get_cfg(cid).get("lang", DEFAULT_LANG)
        label = _MODEL_LABELS.get(model_name, model_name)
        try:
            await query.edit_message_text(
                t("model.switched", _lang, label=label),
                parse_mode="HTML",
            )
        except Exception:
            pass
        return

    # ── Thinking level selection ──────────────────────────────
    if data.startswith("thinking:"):
        choice = data[9:]
        if choice in ("low", "medium", "high"):
            thread_id = getattr(msg, "message_thread_id", None)
            is_priv   = chat.type == ChatType.PRIVATE
            cid       = state.conv_id(chat.id, OWNER_ID, thread_id, is_priv,
                                      state.topic_mode(chat.id))
            state.set_cfg(cid, thinking=choice)
            _lang = state.get_cfg(cid).get("lang", DEFAULT_LANG)
            try:
                text = (
                    f"🧠 Mức suy luận đã chuyển sang <b>{choice.upper()}</b>."
                    if _lang == "vi" else
                    f"🧠 Thinking level switched to <b>{choice.upper()}</b>."
                )
                await query.edit_message_text(text, parse_mode="HTML")
            except Exception:
                pass
            return

    # ── Feed & Monitor actions ───────────────────────────────
    if data.startswith("fd:") or data.startswith("mon:"):
        thread_id = getattr(msg, "message_thread_id", None)
        is_priv   = chat.type == ChatType.PRIVATE
        cid       = state.conv_id(chat.id, OWNER_ID, thread_id, is_priv,
                                  state.topic_mode(chat.id))
        cb_lang   = state.get_lang(cid)
        await _handle_feed_action(query, context, data, cb_lang)
        return

    # ── Follow-up questions ───────────────────────────────────
    if data.startswith("fu:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        _, cache_key, idx_str = parts
        try:
            question = _fq_get(cache_key, int(idx_str))
        except (ValueError, TypeError):
            question = None
        if not question:
            # Get lang for expired followup message
            _fc_chat = query.message.chat if query.message else None
            _fc_tid  = getattr(query.message, "message_thread_id", None) if query.message else None
            _fc_priv = (_fc_chat.type == ChatType.PRIVATE) if _fc_chat else True
            _fc_cid  = state.conv_id(_fc_chat.id if _fc_chat else 0, OWNER_ID,
                                     _fc_tid, _fc_priv, False)
            _fc_lang = state.get_cfg(_fc_cid).get("lang", DEFAULT_LANG)
            await query.answer(
                "❌ Question expired." if _fc_lang == "en" else "❌ Câu hỏi đã hết hạn.",
                show_alert=True
            )
            return

        user      = query.from_user
        thread_id = getattr(msg, "message_thread_id", None)
        is_priv   = chat.type == ChatType.PRIVATE

        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

        try:
            await context.bot.send_message(
                chat_id           = chat.id,
                text              = f"❓ {user.first_name}: {question}",
                message_thread_id = thread_id,
            )
        except Exception:
            pass

        chat_title = getattr(chat, "title", None) or chat.effective_name or "Chat"
        user_name  = user.full_name or str(user.id)

        await _process(
            context.bot,
            chat.id, user.id, msg.message_id,
            thread_id, is_priv, chat_title, user_name, question,
        )


# ─────────────────────────────────────────────────────────────
# Feed action handler
# callback_data format: "fd:{action}:{chat_id}:{msg_id_or_user_id}"
# ─────────────────────────────────────────────────────────────
async def _handle_feed_action(
    query: CallbackQuery,
    context: ContextTypes.DEFAULT_TYPE,
    data: str,
    lang: str = "en",
) -> None:
    from telegram import ChatPermissions

    parts = data.split(":")
    if len(parts) != 4:
        await query.answer(t("toast.invalid_data", lang))
        return

    _, action, raw_cid, raw_id = parts
    try:
        chat_id = int(raw_cid)
        tgt_id  = int(raw_id)
    except ValueError:
        await query.answer(t("toast.invalid_id", lang))
        return

    bot = context.bot

    # ── del ──────────────────────────────────────────────────
    if action == "del":
        try:
            await bot.delete_message(chat_id=chat_id, message_id=tgt_id)
            await query.answer(t("toast.deleted", lang))
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
        except Exception as e:
            await query.answer(f"❌ {e}", show_alert=True)

    # ── pin ──────────────────────────────────────────────────
    elif action == "pin":
        try:
            await bot.pin_chat_message(chat_id=chat_id, message_id=tgt_id,
                                        disable_notification=True)
            await query.answer(t("toast.pinned", lang))
        except Exception as e:
            await query.answer(f"❌ {e}", show_alert=True)

    # ── rep (manual reply) ────────────────────────────────────
    elif action == "rep":
        from telegram import ForceReply
        prompt_chat_id = query.message.chat_id
        try:
            prompt_msg = await bot.send_message(
                chat_id      = prompt_chat_id,
                text         = t("feed.reply.prompt_text", lang,
                                 msg_id=tgt_id, chat_id=chat_id),
                parse_mode   = "HTML",
                reply_markup = ForceReply(
                    selective               = True,
                    input_field_placeholder = t("feed.reply.placeholder", lang),
                ),
            )
            state.feed_reply_set(prompt_chat_id, prompt_msg.message_id, chat_id, tgt_id)
            await query.answer(t("feed.reply.toast", lang))
        except Exception as e:
            await query.answer(f"❌ {e}", show_alert=True)

    # ── warn ─────────────────────────────────────────────────
    elif action == "warn":
        count = state.warn_add(chat_id, tgt_id)
        max_w = state.get_max_warns()
        msg_text = t("feed.warn.msg", lang, uid=tgt_id, count=count, max=max_w)
        if count >= max_w:
            try:
                await bot.ban_chat_member(chat_id=chat_id, user_id=tgt_id)
                state.warn_reset(chat_id, tgt_id)
                msg_text += t("feed.warn.banned", lang)
            except Exception as e:
                msg_text += t("feed.warn.ban_fail", lang, err=e)
        await query.answer(f"⚠️ {count}/{max_w}")
        try:
            await bot.send_message(chat_id=chat_id, text=msg_text, parse_mode="HTML")
        except Exception:
            pass

    # ── mute ─────────────────────────────────────────────────
    elif action == "mute":
        until = datetime.now(tz=timezone.utc) + timedelta(hours=1)
        perms = ChatPermissions(can_send_messages=False)
        try:
            await bot.restrict_chat_member(
                chat_id=chat_id, user_id=tgt_id, permissions=perms, until_date=until
            )
            await query.answer("🔇 Muted 1h.")
            await bot.send_message(chat_id=chat_id,
                                    text=t("feed.mute.msg", lang, uid=tgt_id),
                                    parse_mode="HTML")
        except Exception as e:
            await query.answer(f"❌ {e}", show_alert=True)

    # ── ban ───────────────────────────────────────────────────
    elif action == "ban":
        try:
            await bot.ban_chat_member(chat_id=chat_id, user_id=tgt_id)
            await query.answer("🚫 Banned.")
            await bot.send_message(chat_id=chat_id,
                                    text=t("feed.ban.msg", lang, uid=tgt_id),
                                    parse_mode="HTML")
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
        except Exception as e:
            await query.answer(f"❌ {e}", show_alert=True)

    else:
        await query.answer(t("toast.unknown_action", lang))

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List

from dotenv import load_dotenv
load_dotenv()

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputFile,
    InputTextMessageContent,
    KeyboardButton,
    MenuButtonCommands,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

BASE_DIR = Path(__file__).resolve().parent
CATALOG_PATH = BASE_DIR / "content_catalog.json"
BOT_TOKEN = os.getenv("BOT_TOKEN")
CONTACT_BUTTON_TEXT = "التوصية و الاستفسار"
HIDE_SUMMARIES = True
REQUIRE_CHANNEL = True
SEARCH_BUTTON_TEXT = "🔍 بحث"
SEARCH_NEW_BUTTON_TEXT = "🔍 بحث جديد"
SEARCH_BUTTON_STYLE = "success"   # "primary" / "success" / "danger"  (success = أخضر)
SEARCH_MIN_LEN = 2
SEARCH_MAX_RESULTS = 15
SEARCH_BUTTON_MAX_LEN = 55

REQUIRED_CHANNEL = "@hzoyal"
CHANNEL_URL = "https://t.me/hzoyal"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


# =========================
# Catalog
# =========================
def load_catalog() -> Dict[str, Any]:
    if not CATALOG_PATH.exists():
        raise FileNotFoundError(
            f"Catalog file not found: {CATALOG_PATH}. Create content_catalog.json first."
        )

    with CATALOG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


CATALOG = load_catalog()


# =========================
# Helpers
# =========================
def section_name(section: str) -> str:
    return CATALOG.get("sections", {}).get(section, section)


def is_hidden_node(node: Dict[str, Any]) -> bool:
    return HIDE_SUMMARIES and node.get("id") == "summaries"


def visible_nodes(nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [node for node in nodes if not is_hidden_node(node)]


def get_root_nodes(section: str) -> List[Dict[str, Any]]:
    nodes = CATALOG.get("menus", {}).get(section, [])
    return visible_nodes(nodes)


def get_menu_path(context: ContextTypes.DEFAULT_TYPE) -> List[str]:
    return context.user_data.get("menu_path", [])


def set_menu_path(context: ContextTypes.DEFAULT_TYPE, path: List[str]) -> None:
    context.user_data["menu_path"] = path


def current_section(context: ContextTypes.DEFAULT_TYPE) -> str | None:
    return context.user_data.get("current_section")


def reset_state(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["current_section"] = None
    context.user_data["menu_path"] = []
    context.user_data["search_mode"] = False
    context.user_data["search_results"] = []
    context.user_data["last_search_query"] = ""


def set_section(context: ContextTypes.DEFAULT_TYPE, section: str) -> None:
    context.user_data["current_section"] = section
    context.user_data["menu_path"] = []


def find_node_by_path(section: str, path: List[str]) -> Dict[str, Any] | None:
    nodes = get_root_nodes(section)
    current_node = None

    for node_id in path:
        current_node = next((node for node in nodes if node.get("id") == node_id), None)
        if not current_node:
            return None
        nodes = visible_nodes(current_node.get("children", []))

    return current_node


def get_current_children(section: str, path: List[str]) -> List[Dict[str, Any]]:
    if not path:
        return get_root_nodes(section)
    node = find_node_by_path(section, path)
    if not node:
        return []
    return visible_nodes(node.get("children", []))


def get_current_items(section: str, path: List[str]) -> List[Dict[str, Any]]:
    if not path:
        return []
    node = find_node_by_path(section, path)
    if not node:
        return []
    return node.get("items", [])


def get_path_labels(section: str, path: List[str]) -> List[str]:
    labels = [section_name(section)]
    nodes = get_root_nodes(section)

    for node_id in path:
        node = next((item for item in nodes if item.get("id") == node_id), None)
        if not node:
            break
        labels.append(node.get("label", node_id))
        nodes = visible_nodes(node.get("children", []))

    return labels


def make_download_filename(item: Dict[str, Any]) -> str:
    title = item.get("title", "Royal Library").strip()

    for ch in '<>:"/\\|?*':
        title = title.replace(ch, "-")

    title = " ".join(title.split())

    if not title.lower().endswith(".pdf"):
        title += ".pdf"

    return title


# =========================
# Search
# =========================
def normalize_arabic(text: str) -> str:
    if not text:
        return ""
    text = text.strip().lower()
    text = re.sub(r"[\u064B-\u0652\u0670]", "", text)
    text = re.sub(r"[أإآٱ]", "ا", text)
    text = text.replace("ى", "ي")
    text = text.replace("ة", "ه")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def collect_all_items() -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []

    def walk(nodes: List[Dict[str, Any]], path_labels: List[str], hidden: bool) -> None:
        for node in nodes:
            node_label = node.get("label", "")
            new_path = path_labels + [node_label]
            node_hidden = hidden or is_hidden_node(node)

            for item in node.get("items", []):
                if node_hidden:
                    continue
                results.append(
                    {
                        "title": item.get("title", ""),
                        "description": item.get("description", ""),
                        "file": item.get("file", ""),
                        "path": new_path,
                    }
                )

            children = node.get("children", [])
            if children:
                walk(children, new_path, node_hidden)

    for _section, nodes in CATALOG.get("menus", {}).items():
        walk(nodes, [], False)

    return results


def search_items(query: str, limit: int = SEARCH_MAX_RESULTS) -> List[Dict[str, Any]]:
    q = normalize_arabic(query)
    if len(q) < SEARCH_MIN_LEN:
        return []

    scored: List[tuple] = []
    for item in collect_all_items():
        title_n = normalize_arabic(item["title"])
        if q in title_n:
            score = 0 if title_n.startswith(q) else 1
            scored.append((score, item["title"], item))

    scored.sort(key=lambda x: (x[0], x[1]))
    return [entry[2] for entry in scored[:limit]]


def short_hash(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()[:10]


def find_item_by_hash(h: str) -> Dict[str, Any] | None:
    for item in collect_all_items():
        if short_hash(item.get("title", "")) == h:
            return item
    return None


# =========================
# Keyboards
# =========================
def make_button(text: str, style: str | None = None) -> KeyboardButton:
    if style:
        try:
            return KeyboardButton(text=text, style=style)
        except TypeError:
            pass
    return KeyboardButton(text=text)


def reply_kb(rows: List[List[Any]]) -> ReplyKeyboardMarkup:
    keyboard = []
    for row in rows:
        kb_row = []
        for item in row:
            if isinstance(item, KeyboardButton):
                kb_row.append(item)
            else:
                kb_row.append(KeyboardButton(text=str(item)))
        keyboard.append(kb_row)

    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
        one_time_keyboard=False,
    )


def join_required_keyboard() -> ReplyKeyboardMarkup:
    return reply_kb([["📢 رابط القناة", "✅ تحققت من الانضمام"]])


def search_prompt_keyboard() -> ReplyKeyboardMarkup:
    return reply_kb(
        [
            [make_button(SEARCH_BUTTON_TEXT, style=SEARCH_BUTTON_STYLE)],
            ["⬅️ رجوع", "🏠 الرئيسية"],
        ]
    )


def dynamic_menu_keyboard(section: str, path: List[str]) -> ReplyKeyboardMarkup:
    children = get_current_children(section, path)
    items = get_current_items(section, path)

    rows: List[List[Any]] = []

    for child in children:
        rows.append([child.get("label", "بدون عنوان")])

    for item in items:
        rows.append([item.get("title", "بدون عنوان")])

    if section == "lectures" and not path:
        rows.append([CONTACT_BUTTON_TEXT])

    rows.append([make_button(SEARCH_BUTTON_TEXT, style=SEARCH_BUTTON_STYLE)])
    rows.append(["⬅️ رجوع", "🏠 الرئيسية"])

    return reply_kb(rows)


def search_results_inline_keyboard(results: List[Dict[str, Any]]) -> InlineKeyboardMarkup:
    keyboard = []
    for i, item in enumerate(results):
        title = item.get("title", "")
        display = title if len(title) <= SEARCH_BUTTON_MAX_LEN else title[: SEARCH_BUTTON_MAX_LEN - 1] + "…"
        keyboard.append(
            [InlineKeyboardButton(f"{i + 1}. {display}", callback_data=f"sr_file_{i}")]
        )
    keyboard.append(
        [
            InlineKeyboardButton("🔍 بحث جديد", callback_data="sr_new"),
            InlineKeyboardButton("🏠 الرئيسية", callback_data="sr_main"),
        ]
    )
    return InlineKeyboardMarkup(keyboard)


# =========================
# Menus
# =========================
async def show_dynamic_menu(
    message,
    context: ContextTypes.DEFAULT_TYPE,
    section: str,
) -> None:
    path = get_menu_path(context)
    labels = get_path_labels(section, path)

    children = get_current_children(section, path)
    items = get_current_items(section, path)

    if not children and not items:
        text = (
            " / ".join(labels)
            + "\n\n"
            + "⚠️ لا توجد ملفات متاحة حالياً في هذا القسم.\n"
            + "سيتم إضافة المحتوى قريباً إن شاء الله."
        )
    else:
        text = " / ".join(labels) + "\n\nاختر من القائمة:"

    await message.reply_text(
        text,
        reply_markup=dynamic_menu_keyboard(section, path),
    )


async def show_years_menu(message, context: ContextTypes.DEFAULT_TYPE) -> None:
    section = "lectures"
    set_section(context, section)
    await show_dynamic_menu(message, context, section)


async def show_years_menu_for_chat(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int
) -> None:
    section = "lectures"
    set_section(context, section)
    path = get_menu_path(context)
    labels = get_path_labels(section, path)

    await context.bot.send_message(
        chat_id,
        " / ".join(labels) + "\n\nاختر من القائمة:",
        reply_markup=dynamic_menu_keyboard(section, path),
    )


# =========================
# File delivery (unified)
# =========================
async def deliver_item_to_chat(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    item: Dict[str, Any],
    after_keyboard: ReplyKeyboardMarkup | None = None,
) -> None:
    caption_parts = [f"📄 {item.get('title', 'بدون عنوان')}"]
    if item.get("description"):
        caption_parts.append(item["description"])
    caption = "\n".join(caption_parts)

    file_path_str = item.get("file", "").strip()

    if not file_path_str:
        await context.bot.send_message(
            chat_id,
            f"{caption}\n\n⚠️ الملف غير متوفر حاليًا.",
            reply_markup=after_keyboard,
        )
        return

    file_path = BASE_DIR / file_path_str

    if not file_path.is_file():
        await context.bot.send_message(
            chat_id,
            f"{caption}\n\n⚠️ الملف غير موجود حاليًا على الخادم:\n{file_path}",
            reply_markup=after_keyboard,
        )
        return

    try:
        await context.bot.send_message(chat_id, "⏳ جاري إرسال الملف، قد يستغرق ذلك قليلًا...")

        with file_path.open("rb") as f:
            await context.bot.send_document(
                chat_id=chat_id,
                document=InputFile(f, filename=make_download_filename(item)),
                caption=caption[:1024],
                read_timeout=180,
                write_timeout=300,
                connect_timeout=30,
                pool_timeout=30,
                protect_content=True,
            )

    except TimedOut:
        await context.bot.send_message(
            chat_id,
            "⚠️ استغرق إرسال الملف وقتًا طويلًا.\nجرّب مرة أخرى.",
            reply_markup=after_keyboard,
        )
        return

    except NetworkError:
        await context.bot.send_message(
            chat_id,
            "⚠️ حدثت مشكلة في الاتصال أثناء إرسال الملف.\nجرّب مرة أخرى بعد قليل.",
            reply_markup=after_keyboard,
        )
        return

    if after_keyboard:
        await context.bot.send_message(
            chat_id,
            "اختر ملفًا آخر أو ارجع للقائمة:",
            reply_markup=after_keyboard,
        )


# =========================
# Search flow (interactive)
# =========================
async def show_search_prompt(message, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["search_mode"] = True
    context.user_data["search_results"] = []

    await message.reply_text(
        "🔍 اكتب اسم المحاضرة أو أول جزء منه:",
        reply_markup=search_prompt_keyboard(),
    )


async def do_search(message, context: ContextTypes.DEFAULT_TYPE, query: str) -> None:
    context.user_data["search_mode"] = False
    normalized = normalize_arabic(query)

    if len(normalized) < SEARCH_MIN_LEN:
        context.user_data["search_mode"] = True
        await message.reply_text(
            f"🔍 اكتب حرفين على الأقل للبحث:",
            reply_markup=search_prompt_keyboard(),
        )
        return

    results = search_items(query, limit=SEARCH_MAX_RESULTS)
    context.user_data["search_results"] = results
    context.user_data["last_search_query"] = query

    if not results:
        context.user_data["search_mode"] = True
        await message.reply_text(
            f"❌ لا توجد نتائج لـ: {query}\nجرّب كلمة أخرى.",
            reply_markup=search_prompt_keyboard(),
        )
        return

    await message.reply_text(
        f"🔍 نتائج البحث عن: {query}\n"
        f"عدد النتائج: {len(results)}\n\n"
        f"اختر ملفًا من الأزرار أدناه:",
        reply_markup=search_results_inline_keyboard(results),
    )


# =========================
# Callback handlers
# =========================
async def search_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return

    await query.answer()

    data = query.data or ""
    chat_id = query.message.chat_id if query.message else query.from_user.id

    if data.startswith("sr_file_"):
        try:
            idx = int(data[len("sr_file_"):])
        except ValueError:
            return

        results = context.user_data.get("search_results", [])
        if 0 <= idx < len(results):
            item = results[idx]
            await deliver_item_to_chat(
                context,
                chat_id,
                item,
                after_keyboard=search_prompt_keyboard(),
            )
        return

    if data == "sr_new":
        context.user_data["search_mode"] = True
        context.user_data["search_results"] = []
        await context.bot.send_message(
            chat_id,
            "🔍 اكتب اسم المحاضرة أو أول جزء منه:",
            reply_markup=search_prompt_keyboard(),
        )
        return

    if data == "sr_main":
        reset_state(context)
        await show_years_menu_for_chat(context, chat_id)
        return


# =========================
# Inline search (typing @bot in any chat)
# =========================
async def inline_search_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    inline_query = update.inline_query
    if not inline_query:
        return

    query = (inline_query.query or "").strip()

    if not query or len(normalize_arabic(query)) < SEARCH_MIN_LEN:
        await inline_query.answer(
            [
                InlineQueryResultArticle(
                    id="hint",
                    title="🔍 اكتب اسم المحاضرة",
                    description=f"على الأقل {SEARCH_MIN_LEN} أحرف",
                    input_message_content=InputTextMessageContent(
                        "🔍 للبحث في البوت أرسل /start"
                    ),
                )
            ],
            cache_time=0,
        )
        return

    results_data = search_items(query, limit=20)

    if not results_data:
        await inline_query.answer(
            [
                InlineQueryResultArticle(
                    id="no_results",
                    title=f"❌ لا توجد نتائج لـ: {query}",
                    description="جرّب كلمة أخرى",
                    input_message_content=InputTextMessageContent(
                        f"❌ لا توجد نتائج لـ: {query}"
                    ),
                )
            ],
            cache_time=0,
        )
        return

    bot_username = context.bot.username
    inline_results = []

    for i, item in enumerate(results_data):
        title = item.get("title", "")
        path_str = " / ".join(item.get("path", []))
        h = short_hash(title)

        inline_results.append(
            InlineQueryResultArticle(
                id=str(i),
                title=title,
                description=path_str,
                input_message_content=InputTextMessageContent(
                    message_text=(
                        f"📄 {title}\n"
                        f"📁 {' / '.join(item.get('path', []))}\n\n"
                        f"🔗 للحصول على الملف اضغط الزر أدناه."
                    )
                ),
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "📥 احصل على الملف",
                                url=f"https://t.me/{bot_username}?start=s_{h}",
                            )
                        ]
                    ]
                ),
            )
        )

    await inline_query.answer(inline_results, cache_time=0)


# =========================
# Channel membership
# =========================
async def is_user_joined(bot, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id=REQUIRED_CHANNEL, user_id=user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        return False


async def require_channel_if_enabled(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if not REQUIRE_CHANNEL:
        return True
    if not update.message:
        return False

    user_id = update.effective_user.id if update.effective_user else None

    if not user_id or not await is_user_joined(context.bot, user_id):
        await update.message.reply_text(
            "لاستخدام البوت يجب أولًا الانضمام إلى القناة.\n"
            "اضغط زر (📢 رابط القناة) للحصول على الرابط، ثم اضغط (✅ تحققت من الانضمام).",
            reply_markup=join_required_keyboard(),
        )
        return False
    return True


# =========================
# Startup config
# =========================
async def post_init(application: Application) -> None:
    await application.bot.set_my_commands(
        [
            BotCommand("start", "بدء البوت"),
            BotCommand("help", "المساعدة"),
        ]
    )
    await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())


# =========================
# Commands
# =========================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    reset_state(context)

    if not update.message:
        return

    if not await require_channel_if_enabled(update, context):
        return

    # Deep link handling (from inline search)
    if context.args:
        arg = context.args[0]
        if arg.startswith("s_"):
            h = arg[2:]
            item = find_item_by_hash(h)
            if item:
                await deliver_item_to_chat(
                    context,
                    update.effective_chat.id,
                    item,
                    after_keyboard=dynamic_menu_keyboard("lectures", []),
                )
                await show_years_menu(update.message, context)
                return

    user = update.effective_user
    user_name = user.first_name if user else "صديقي"

    await update.message.reply_text(
        f"أهلًا {user_name} 👋\n\n"
        f"مرحبًا بك في بوت {CATALOG.get('faculty_name', 'كلية الاقتصاد - طرطوس')}"
    )

    await show_years_menu(update.message, context)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return

    if not await require_channel_if_enabled(update, context):
        return

    text = (
        "طريقة الاستخدام:\n"
        "1) اختر السنة\n"
        "2) اختر الفصل\n"
        "3) اختر المادة\n"
        "4) اختر: دورات المادة / مقررات المادة / ملخصات\n"
        "5) اختر الملف المطلوب\n\n"
        "🔍 البحث داخل البوت:\n"
        "- اضغط زر (🔍 بحث)\n"
        "- أو اكتب أول كلمة من اسم المحاضرة\n\n"
        "🔎 البحث المضمن (من أي محادثة):\n"
        "- اكتب: @اسم_البوت كلمة_البحث\n\n"
        "الأوامر:\n"
        "/start - بدء البوت\n"
        "/help - المساعدة\n"
        "/reload - إعادة تحميل الفهرس"
    )

    await update.message.reply_text(text)
    await show_years_menu(update.message, context)


async def reload_catalog(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global CATALOG

    if not update.message:
        return

    allowed_admins = set(CATALOG.get("admin_user_ids", []))
    user_id = update.effective_user.id if update.effective_user else None

    if allowed_admins and user_id not in allowed_admins:
        await update.message.reply_text("ليس لديك صلاحية لاستخدام هذا الأمر.")
        return

    try:
        CATALOG = load_catalog()
        reset_state(context)

        await update.message.reply_text("تمت إعادة تحميل الفهرس بنجاح ✅")
        await show_years_menu(update.message, context)

    except Exception as exc:
        logger.exception("Failed to reload catalog")
        await update.message.reply_text(f"حدث خطأ أثناء إعادة التحميل: {exc}")


# =========================
# Main text router
# =========================
async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message or not message.text:
        return

    text = message.text.strip()
    user_id = update.effective_user.id if update.effective_user else None

    # Channel buttons
    if REQUIRE_CHANNEL and text == "📢 رابط القناة":
        await message.reply_text(
            f"رابط القناة:\n{CHANNEL_URL}",
            reply_markup=join_required_keyboard(),
        )
        return

    if REQUIRE_CHANNEL and text == "✅ تحققت من الانضمام":
        if user_id and await is_user_joined(context.bot, user_id):
            reset_state(context)
            await message.reply_text("تم التحقق من الانضمام ✅")
            await show_years_menu(message, context)
        else:
            await message.reply_text(
                "لم يتم التحقق من الانضمام بعد.\n"
                "ادخل إلى القناة أولًا ثم اضغط الزر مرة ثانية.",
                reply_markup=join_required_keyboard(),
            )
        return

    if not await require_channel_if_enabled(update, context):
        return

    if text == CONTACT_BUTTON_TEXT:
        await message.reply_text(
            CATALOG.get("contact_text", "لا توجد معلومات حالياً."),
            reply_markup=dynamic_menu_keyboard("lectures", []),
        )
        return

    if text in {"🚀 Start", "🏠 الرئيسية"}:
        reset_state(context)
        await show_years_menu(message, context)
        return

    if text in {SEARCH_BUTTON_TEXT, SEARCH_NEW_BUTTON_TEXT}:
        await show_search_prompt(message, context)
        return

    if text == "⬅️ رجوع":
        if context.user_data.get("search_mode") or context.user_data.get("search_results"):
            reset_state(context)
            await show_years_menu(message, context)
            return

        section = current_section(context)
        path = get_menu_path(context)

        if section and path:
            path.pop()
            set_menu_path(context, path)
            await show_dynamic_menu(message, context, section)
            return

        await show_years_menu(message, context)
        return

    if context.user_data.get("search_mode"):
        await do_search(message, context, text)
        return

    section = current_section(context)
    if section:
        path = get_menu_path(context)

        children = get_current_children(section, path)
        selected_child = next(
            (child for child in children if child.get("label") == text), None
        )

        if selected_child:
            path.append(selected_child.get("id"))
            set_menu_path(context, path)
            await show_dynamic_menu(message, context, section)
            return

        items = get_current_items(section, path)
        selected_item = next(
            (item for item in items if item.get("title") == text), None
        )

        if selected_item:
            await deliver_item_to_chat(
                context,
                message.chat_id,
                selected_item,
                after_keyboard=dynamic_menu_keyboard(section, path),
            )
            return

    # Fallback: treat as search query
    await do_search(message, context, text)


# =========================
# Error handler
# =========================
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Unhandled exception:", exc_info=context.error)


# =========================
# Main
# =========================
def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN environment variable is missing. "
            "Set it before running the bot."
        )

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .connect_timeout(30)
        .read_timeout(180)
        .write_timeout(300)
        .pool_timeout(30)
        .build()
    )

    private_chat = filters.ChatType.PRIVATE

    application.add_handler(CommandHandler("start", start, filters=private_chat))
    application.add_handler(CommandHandler("help", help_command, filters=private_chat))
    application.add_handler(CommandHandler("reload", reload_catalog, filters=private_chat))

    application.add_handler(InlineQueryHandler(inline_search_handler))
    application.add_handler(CallbackQueryHandler(search_callback_handler, pattern=r"^sr_"))

    application.add_handler(
        MessageHandler(
            private_chat & filters.TEXT & ~filters.COMMAND,
            text_router,
        )
    )

    application.add_error_handler(error_handler)

    logger.info("Bot is starting...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
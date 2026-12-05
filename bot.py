import asyncio, datetime as dt, difflib, html, json, logging, os, random, re
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import (BotCommand, InlineKeyboardButton as B, InlineKeyboardMarkup as KB,
                      MenuButtonWebApp, WebAppInfo)
from telegram.error import BadRequest, Forbidden
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, MessageHandler,
                          PollAnswerHandler, filters)

import config as C, database as db

try:
    from openai import AsyncOpenAI
    AI_KEY = os.getenv('AI_API_KEY') or C.OPENAI_API_KEY
    AI_BASE = os.getenv('AI_BASE_URL') or None          # masalan: https://api.groq.com/openai/v1
    AI = AsyncOpenAI(api_key=AI_KEY, base_url=AI_BASE) if AI_KEY else None
except ImportError:
    AI = None
AI_MODEL = os.getenv('AI_MODEL') or C.AI_MODEL
STT_MODEL = os.getenv('STT_MODEL') or C.STT_MODEL

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)

BASE = Path(__file__).parent
load = lambda p: json.loads((BASE / p).read_text("utf-8"))
VOCAB = load("webapp/vocab.json")          # bot ham, Web App ham shu fayldan o'qiydi
DRILLS = load("webapp/grammar_drills.json")
GRAM = load("grammar.json")
VT = load("data/vortrag.json")             # Goethe B2 Sprechen Teil 1 mavzulari va iboralar

SYS = ("You are DeutschPower AI, a friendly German tutor for CEFR level {lvl}. Reply mainly in simple German "
       "suited to that level, gently correct mistakes and explain each correction briefly in Uzbek. "
       "End with a short follow-up question to keep the conversation going.")
WSYS = ("You are a strict but kind German writing examiner for CEFR level {lvl}. Reply in Uzbek with German examples. "
        "Format: 1) Ball: X/10; 2) Xatolar va to'g'ri variantlari (ro'yxat); 3) Tuzatilgan to'liq matn; "
        "4) Lug'at va uslub bo'yicha 2 ta maslahat.")
VSYS = ("You are a Goethe-Zertifikat B2 examiner for Sprechen Teil 1 (Vortrag). The student's topic is: {topic}. "
        "Judge the talk against this structure: Einleitung, Möglichkeiten, Vorteile, Nachteil, Meinung/beste Möglichkeit, "
        "Fazit, Ende. Reply in Uzbek with German examples, in this format: 1) Ball: X/10; 2) Struktura: which parts are "
        "present or missing; 3) Xatolar va to'g'ri variantlari (ro'yxat); 4) Yaxshilangan qisqa variant (nemischa); "
        "5) 2 ta maslahat. Be honest but encouraging. Do not invent things the student did not say.")

esc = html.escape
WEB = B("🚀 DeutschPower App", web_app=WebAppInfo(url=C.WEBAPP_URL)) if C.WEBAPP_URL else None
BACK = [B("🏠 Bosh menyu", callback_data="home")]
EXIT = KB([[B("❌ Chiqish", callback_data="home")]])
bar = lambda p, n=10: "▰" * round(p * n) + "▱" * (n - round(p * n))
ART = re.compile(r"^(der|die|das) \S", re.I)


def home_kb():
    rows = [[WEB]] if WEB else []
    rows += [[B("📅 Kunlik dars (10 so'z)", callback_data="mini"), B("🗺 Daraja yo'li", callback_data="path")],
             [B("📚 Kun so'zi", callback_data="word"), B("🎯 Quiz", callback_data="quizmenu")],
             [B("🔁 Takrorlash", callback_data="review"), B("📖 Grammatika", callback_data="gram")],
             [B("🎤 Vortrag B2", callback_data="vortrag"), B("✍️ Schreiben", callback_data="write")],
             [B("🎙 Talaffuz", callback_data="say"), B("🤖 AI Ustoz", callback_data="ai")],
             [B("🏆 Reyting", callback_data="top"), B("📊 Natijam", callback_data="stats")],
             [B("👥 Do'stlar", callback_data="invite"), B("⚙️ Sozlamalar", callback_data="settings")]]
    return KB(rows)


async def show(u, text, kb=None):
    """Tugmadan kelsa xabarni tahrirlaydi, aks holda yangi xabar yuboradi."""
    cq = u.callback_query
    if cq:
        await cq.answer()
        try:
            return await cq.edit_message_text(text, reply_markup=kb, parse_mode="HTML")
        except BadRequest as e:
            if "not modified" in str(e):
                return
    await u.effective_chat.send_message(text, reply_markup=kb, parse_mode="HTML")


async def send_long(chat, text, kb=None):
    """Telegram 4096 belgi limitiga qarab bo'lib yuboradi."""
    parts = [text[i:i + 4000] for i in range(0, len(text), 4000)] or [""]
    for i, p in enumerate(parts):
        await chat.send_message(p, reply_markup=kb if i == len(parts) - 1 else None)


def me_of(u):
    usr = u.effective_user
    db.touch(usr.id, usr.first_name)
    return db.get(usr.id)


def goal_line(uid):
    d = db.daily_xp(uid)
    done = "✅" if d >= C.DAILY_GOAL else "🎯"
    return f"{done} Kunlik maqsad: {bar(min(d / C.DAILY_GOAL, 1))} {min(d, C.DAILY_GOAL)}/{C.DAILY_GOAL} XP"


# ───────────────────────── Bosh menyu ─────────────────────────
async def start(u, ctx):
    ctx.user_data["ai"] = False
    usr = u.effective_user
    new = db.touch(usr.id, usr.first_name)
    if new and ctx.args and ctx.args[0].startswith("ref_"):      # referal havola orqali kelgan
        try:
            ref = int(ctx.args[0][4:])
        except ValueError:
            ref = 0
        if ref and ref != usr.id and db.q("SELECT 1 FROM users WHERE id=?", (ref,)):
            db.q("UPDATE users SET ref=? WHERE id=?", (ref, usr.id))
            db.add_xp(ref, 50)
            db.add_xp(usr.id, 20)
            try:
                await ctx.bot.send_message(ref, f"🎉 Do'stingiz <b>{esc(usr.first_name)}</b> qo'shildi! +50 XP", parse_mode="HTML")
            except Exception:
                pass
    me = db.get(usr.id)
    await show(u, f"👋 <b>{esc(usr.first_name)}</b>, <b>DeutschPower</b>ga xush kelibsiz! 🇩🇪\n\n"
                  f"{db.rank(me['xp'])}  •  ⭐ {me['xp']} XP  •  🔥 {me['streak']} kun  •  🎓 {me['level']}\n"
                  f"{goal_line(me['id'])}\n\nBugun nimani o'rganamiz?", home_kb())


async def word(u, ctx):
    me = me_of(u)
    de, uz, ex, *_ = random.choice(VOCAB[me["level"]])
    if len(_) > 1 and _[1]:
        ex = f"{ex}\n💡 {_[1]}" if ex else f"💡 {_[1]}"
    exline = f"💬 <i>{esc(ex)}</i>" if ex else ""
    db.add_xp(me["id"], 2)
    await show(u, f"📚 <b>{me['level']} • So'z kartasi</b>\n\n🇩🇪 <b>{esc(de)}</b>\n🇺🇿 <tg-spoiler>{esc(uz)}</tg-spoiler>\n\n"
                  f"{exline}\n\n<i>Tarjimani ko'rish uchun bosing • +2 XP</i>",
               KB([[B("➡️ Keyingi so'z", callback_data="word")], BACK]))


# ───────────────────────── Quiz ─────────────────────────
async def quizmenu(u, ctx):
    await show(u, "🎯 <b>Quiz turini tanlang</b>",
               KB([[B("🇩🇪→🇺🇿 Tarjima", callback_data="quiz_tr"), B("🇺🇿→🇩🇪 Teskari", callback_data="quiz_rev")],
                   [B("🧩 Artikl (der/die/das)", callback_data="quiz_art")],
                   [B("📐 Grammatika testi", callback_data="gq")], BACK]))


def make_quiz(level, kind):
    words = VOCAB.get(level) or VOCAB["A1"]
    if len(words) < 4:
        words = VOCAB["A1"]
    if kind == "art":
        arts = [w for w in words if ART.match(w[0])]
        if arts:
            de, uz, ex, *_ = random.choice(arts)
            art, noun = de.split(" ", 1)
            opts = ["der", "die", "das"]
            return f"🧩 Qaysi artikl?\n___ {noun}  ({uz})", opts, opts.index(art.lower()), de, uz, ex
        kind = "tr"
    de, uz, ex, *_ = random.choice(words)
    pool = [w for w in words if w[1] != uz and w[0] != de]
    others = random.sample(pool, 3)
    if kind == "rev":
        opts = [de] + [w[0] for w in others]
        question = f"🇺🇿 «{uz}» — nemischasi?"
        correct = de
    else:
        opts = [uz] + [w[1] for w in others]
        question = f"🇩🇪 «{de}» — o'zbekchasi?"
        correct = uz
    random.shuffle(opts)
    return question, opts, opts.index(correct), de, uz, ex


def remember(ctx, poll_id, info):
    bd = ctx.bot_data
    bd[poll_id] = info
    while len(bd) > 500:          # javob berilmagan quizlar xotirani to'ldirib yubormasligi uchun
        bd.pop(next(iter(bd)))


async def quiz(u, ctx):
    cq = u.callback_query
    if cq:
        await cq.answer()
    kind = cq.data.split("_")[1] if cq and "_" in cq.data else "tr"
    me = me_of(u)
    text, opts, right, de, uz, ex = make_quiz(me["level"], kind)
    m = await u.effective_chat.send_poll(
        text, opts, type="quiz", correct_option_id=right, is_anonymous=False, explanation=(f"💬 {ex}" if ex else uz)[:200],
        reply_markup=KB([[B("➡️ Keyingi savol", callback_data=f"quiz_{kind}")], BACK]))
    remember(ctx, m.poll.id, (right, de, uz, ex))


async def gquiz(u, ctx):
    if u.callback_query:
        await u.callback_query.answer()
    me_of(u)
    p, opts, right, why = random.choice(DRILLS)
    m = await u.effective_chat.send_poll(f"Qaysi variant to'g'ri?\n\n{p}", opts, type="quiz", correct_option_id=right,
                                         is_anonymous=False, explanation=why[:200],
                                         reply_markup=KB([[B("➡️ Keyingi", callback_data="gq")], BACK]))
    remember(ctx, m.poll.id, (right, None, None, None))


async def poll_answer(u, ctx):
    a = u.poll_answer
    info = ctx.bot_data.pop(a.poll_id, None)
    if info is None:
        return
    right, de, uz, ex = info
    db.touch(a.user.id, a.user.first_name)
    ok = bool(a.option_ids) and a.option_ids[0] == right
    db.add_xp(a.user.id, 10 if ok else 1, ok)
    if not ok and de:
        db.add_mistake(a.user.id, de, uz, ex)      # xato so'z takrorlash daftariga tushadi
    elif ok and de:
        mark_known(a.user.id, db.get(a.user.id)["level"], de)


# ───────────────────────── Natija, reyting, sozlamalar ─────────────────────────
async def stats(u, ctx):
    me = me_of(u)
    acc = round(me["correct"] / me["total"] * 100) if me["total"] else 0
    p, hi = db.progress(me["xp"])
    await show(u, f"📊 <b>Sizning natijangiz</b>\n\n{db.rank(me['xp'])}\n{bar(p)} {round(p*100)}%"
                  f"{f' (keyingi daraja: {hi} XP)' if hi else ''}\n\n{goal_line(me['id'])}\n\n⭐ XP: <b>{me['xp']}</b>\n"
                  f"🔥 Streak: <b>{me['streak']} kun</b>\n🎓 Daraja: <b>{me['level']}</b>\n"
                  f"🎯 Quiz aniqligi: <b>{acc}%</b> ({me['correct']}/{me['total']})\n"
                  f"🔁 Takrorlash navbatida: <b>{db.due_count(me['id'])}</b> ta", KB([BACK]))


async def top(u, ctx):
    cq = u.callback_query
    if cq and cq.data == "topall":
        rows = db.q("SELECT name, xp AS p, streak FROM users ORDER BY xp DESC LIMIT 10")
        head = "🏆 <b>Barcha vaqtdagi reyting</b>"
    else:
        rows = db.q("SELECT name, wxp AS p, streak FROM users WHERE wk=? ORDER BY wxp DESC LIMIT 10", (db.week(),))
        head = "🔥 <b>Haftalik musobaqa</b> (har dushanba yangilanadi)"
    medals = ["🥇", "🥈", "🥉"] + ["▫️"] * 7
    lines = [f"{medals[i]} <b>{esc(r['name'] or '?')}</b> — {r['p']} XP  🔥{r['streak']}" for i, r in enumerate(rows)]
    await show(u, head + "\n\n" + ("\n".join(lines) or "Hali hech kim yo'q — birinchi bo'ling!"),
               KB([[B("📅 Haftalik", callback_data="top"), B("🏆 Hammasi", callback_data="topall")], BACK]))


async def levels(u, ctx):
    await show(u, "🌐 <b>Darajangizni tanlang:</b>",
               KB([[B(f"🎓 {l}", callback_data=f"lvl_{l}") for l in VOCAB], BACK]))


async def setlvl(u, ctx):
    lvl = u.callback_query.data.split("_")[1]
    me_of(u)
    db.q("UPDATE users SET level=? WHERE id=?", (lvl, u.effective_user.id))
    await start(u, ctx)


async def settings(u, ctx):
    me = me_of(u)
    on = bool(me["remind"])
    await show(u, f"⚙️ <b>Sozlamalar</b>\n\n🎓 Daraja: <b>{me['level']}</b>\n"
                  f"⏰ Kunlik eslatma (09:00): <b>{'yoqilgan' if on else 'o‘chirilgan'}</b>",
               KB([[B(f"⏰ Eslatma: {'o‘chirish' if on else 'yoqish'}", callback_data="remind")],
                   [B("🌐 Darajani o'zgartirish", callback_data="levels")], BACK]))


async def toggle_remind(u, ctx):
    me = me_of(u)
    db.q("UPDATE users SET remind=? WHERE id=?", (0 if me["remind"] else 1, me["id"]))
    await settings(u, ctx)


async def help_(u, ctx):
    await show(u, f"💬 <b>Yordam</b>\n\n/start — bosh menyu\n/word — so'z kartasi\n/quiz — quiz\n/review — takrorlash\n"
                  f"/vortrag — Goethe B2 Vortrag\n/stats — natijam\n/top — reyting\n\nSavollar uchun: {C.ADMIN}", KB([BACK]))


async def admin(u, ctx):
    if not C.ADMIN_ID or u.effective_user.id != C.ADMIN_ID:
        return
    t, a, w = db.stats_admin()
    await u.message.reply_html(f"🛠 <b>Admin</b>\n\n👥 Jami: <b>{t}</b>\n🟢 Bugun faol: <b>{a}</b>\n📅 Shu hafta faol: <b>{w}</b>")


# ───────────────────────── Takrorlash va grammatika ─────────────────────────
async def review(u, ctx):
    uid = me_of(u)["id"]
    w = db.due_word(uid)
    if not w:
        return await show(u, "🔁 <b>Takrorlash</b>\n\nHozircha takrorlanadigan so'z yo'q. Quizda xato qilgan so'zlaringiz shu yerga tushadi 👏", KB([BACK]))
    ctx.user_data["rv"] = w["de"]
    await show(u, f"🔁 <b>Takrorlash</b> • navbatda: {db.due_count(uid)} ta\n\n🇩🇪 <b>{esc(w['de'])}</b>\n🇺🇿 <tg-spoiler>{esc(w['uz'])}</tg-spoiler>\n\n"
                  + ((f"💬 <i>{esc(w['ex'])}</i>\n\n" if w["ex"] else "") + "Esladingizmi?"),
               KB([[B("✅ Esladim", callback_data="rv_1"), B("❌ Yana takror", callback_data="rv_0")], BACK]))


async def review_ans(u, ctx):
    ok = u.callback_query.data == "rv_1"
    de = ctx.user_data.pop("rv", None)
    if de:
        db.review(u.effective_user.id, de, ok)
        db.add_xp(u.effective_user.id, 5 if ok else 1)
    await review(u, ctx)


async def gram(u, ctx):
    lvl = me_of(u)["level"]
    await show(u, f"📖 <b>Grammatika • {lvl}</b>\n\nDarsni tanlang:",
               KB([[B(t, callback_data=f"g_{i}")] for i, (t, _) in enumerate(GRAM.get(lvl, []))] + [BACK]))


async def gram_item(u, ctx):
    t, body = GRAM[me_of(u)["level"]][int(u.callback_query.data[2:])]
    await show(u, f"📖 <b>{t}</b>\n\n{body}", KB([[B("⬅️ Darslar", callback_data="gram")], BACK]))


# ───────────────────────── Goethe B2: Vortrag ─────────────────────────
PER = 8


async def vortrag(u, ctx):
    cq = u.callback_query
    page = int(cq.data[3:]) if cq and re.fullmatch(r"vp_\d+", cq.data) else 0
    ctx.user_data["ai"] = False
    topics = VT["topics"]
    chunk = range(page * PER, min((page + 1) * PER, len(topics)))
    rows = [[B(f"{i + 1}. {topics[i]}", callback_data=f"vt_{i}")] for i in chunk]
    nav = []
    if page > 0:
        nav.append(B("⬅️", callback_data=f"vp_{page - 1}"))
    if (page + 1) * PER < len(topics):
        nav.append(B("➡️", callback_data=f"vp_{page + 1}"))
    await show(u, "🎤 <b>Goethe B2 • Sprechen Teil 1 (Vortrag)</b>\n\nMavzuni tanlang. Keyin Vortragingizni matn yoki "
                  "<b>ovozli xabar</b> bilan yuborasiz, men baholayman.", KB(rows + ([nav] if nav else []) + [BACK]))


async def vt_topic(u, ctx):
    i = int(u.callback_query.data[3:])
    topic = VT["topics"][i]
    me_of(u)
    ctx.user_data.update(ai="vortrag", topic=topic, hist=[])
    steps = "\n\n".join(f"<b>{t}</b>\n{esc(p.replace('{t}', topic))}" for t, p in VT["structure"])
    await show(u, f"🎤 <b>{esc(topic)}</b>\n\n{steps}\n\n👉 Endi Vortragingizni <b>matn</b> yoki <b>ovozli xabar</b> qilib yuboring.",
               KB([[B("📋 Iboralar (Redemittel)", callback_data="vr")], [B("⬅️ Mavzular", callback_data="vortrag")], BACK]))


async def redemittel(u, ctx):
    body = "\n\n".join(f"<b>{t}</b>\n{esc(p)}" for t, p in VT["redemittel"])
    await show(u, f"📋 <b>B2 Redemittel</b>\n\n{body}", KB([[B("⬅️ Mavzular", callback_data="vortrag")], BACK]))


# ───────────────────────── AI: Ustoz, Schreiben, Vortrag ─────────────────────────
async def ai_on(u, ctx):
    ctx.user_data.update(ai="chat", hist=[])
    await show(u, "🤖 <b>AI Ustoz yoqildi!</b>\n\nMenga nemis tilida yozing — xatolaringizni tuzataman va "
                  "o'zbekcha tushuntiraman. Masalan: <i>Hallo! Ich heiße Ali.</i>", EXIT)


async def write_on(u, ctx):
    ctx.user_data.update(ai="write", hist=[])
    await show(u, "✍️ <b>Schreiben tekshiruvi</b>\n\nNemis tilida matn yozing (3–8 gap). Men uni baholayman: ball (10 dan), xatolar, "
                  "tuzatilgan variant va maslahatlar.\n\nMasalan: <i>Ich wohne in Taschkent. Ich lerne seit einem Jahr Deutsch...</i>", EXIT)


async def ask_ai(u, ctx, text):
    mode = ctx.user_data.get("ai")
    chat_ = u.effective_chat
    if not AI:
        return await chat_.send_message("🤖 AI hali yoqilmagan (AI_API_KEY sozlanmagan).")
    me = me_of(u)
    if not db.ai_use(me["id"], C.AI_DAILY_LIMIT):
        return await chat_.send_message(f"⏳ Bugungi AI limiti ({C.AI_DAILY_LIMIT} ta so'rov) tugadi. Ertaga davom etamiz!")
    await chat_.send_chat_action("typing")
    hist = ctx.user_data.setdefault("hist", [])
    if mode == "vortrag":
        msgs = [{"role": "system", "content": VSYS.format(topic=ctx.user_data.get("topic", "?"))},
                {"role": "user", "content": text}]
        xp = 20
        kb = KB([[B("🔄 Yana urinish", callback_data=f"vt_{VT['topics'].index(ctx.user_data['topic'])}")
                  if ctx.user_data.get("topic") in VT["topics"] else B("🎤 Mavzular", callback_data="vortrag")],
                 [B("🎤 Boshqa mavzu", callback_data="vortrag")], BACK])
    else:
        hist.append({"role": "user", "content": text})
        system = (WSYS if mode == "write" else SYS).format(lvl=me["level"])
        msgs = [{"role": "system", "content": system}] + hist[-8:]
        xp = 15 if mode == "write" else 3
        kb = EXIT
    try:
        r = await AI.chat.completions.create(model=AI_MODEL, messages=msgs)
        ans = r.choices[0].message.content
    except Exception:
        logging.exception("AI xatosi")
        if mode != "vortrag" and hist:
            hist.pop()
        return await chat_.send_message("⚠️ AI hozir band, birozdan so'ng urinib ko'ring.")
    if mode != "vortrag":
        hist.append({"role": "assistant", "content": ans})
    db.add_xp(me["id"], xp)
    await send_long(chat_, ans, kb)


async def chat(u, ctx):
    if not ctx.user_data.get("ai"):
        return await lookup(u, ctx)
    await ask_ai(u, ctx, u.message.text)


# ───────────────────────── Talaffuz va ovoz ─────────────────────────
async def say(u, ctx):
    de, uz, ex, *_ = random.choice([w for w in (VOCAB.get(me_of(u)["level"]) or VOCAB["A1"]) if w[2]] or VOCAB["A1"])
    ctx.user_data.update(ai=False, say=ex)
    await show(u, f"🎙 <b>Talaffuz mashqi</b>\n\nQuyidagi gapni <b>ovozli xabar</b> bilan ayting:\n\n🇩🇪 <b>{esc(ex)}</b>\n🇺🇿 <i>{esc(de)} — {esc(uz)}</i>",
               KB([[B("➡️ Boshqa gap", callback_data="say")], BACK]))


async def transcribe(ctx, voice_msg):
    f = await (await ctx.bot.get_file(voice_msg.file_id)).download_as_bytearray()
    r = await AI.audio.transcriptions.create(model=STT_MODEL, file=("voice.ogg", bytes(f)), language="de")
    return r.text


async def voice(u, ctx):
    mode = ctx.user_data.get("ai")
    if not AI:
        return await u.message.reply_text("🎙 Bu funksiya uchun AI_API_KEY sozlanishi kerak.")
    if mode == "vortrag":                                   # ovozli Vortrag: matnga o'giramiz va baholaymiz
        await u.effective_chat.send_chat_action("typing")
        try:
            text = await transcribe(ctx, u.message.voice)
        except Exception:
            logging.exception("Whisper xatosi")
            return await u.message.reply_text("⚠️ Ovozni tahlil qilib bo'lmadi, qayta urinib ko'ring.")
        await u.message.reply_html(f"🎧 <b>Eshitildi:</b>\n<i>{esc(text)}</i>")
        return await ask_ai(u, ctx, text)
    target = ctx.user_data.get("say")
    if not target:
        return await u.message.reply_text("Avval menyudan 🎙 Talaffuz ni tanlang.", reply_markup=home_kb())
    await u.effective_chat.send_chat_action("typing")
    try:
        text = await transcribe(ctx, u.message.voice)
    except Exception:
        logging.exception("Whisper xatosi")
        return await u.message.reply_text("⚠️ Ovozni tahlil qilib bo'lmadi, qayta urinib ko'ring.")
    norm = lambda t: re.sub(r"[^\w\s]", "", t.lower()).strip()
    p = round(difflib.SequenceMatcher(None, norm(target), norm(text)).ratio() * 100)
    db.add_xp(me_of(u)["id"], 15 if p >= 85 else 8 if p >= 60 else 2)
    verdict = "🏆 Ajoyib!" if p >= 85 else "👍 Yaxshi, yana urinib ko'ring" if p >= 60 else "💪 Sekinroq va aniqroq ayting"
    await u.message.reply_html(f"{verdict}\n\nAniqlik: <b>{p}%</b>\n🎯 Kerak: <i>{esc(target)}</i>\n👂 Eshitildi: <i>{esc(text)}</i>",
                               reply_markup=KB([[B("➡️ Keyingi gap", callback_data="say")], BACK]))


async def invite(u, ctx):
    me = me_of(u)
    n = db.q("SELECT COUNT(*) c FROM users WHERE ref=?", (me["id"],))[0]["c"]
    await show(u, "👥 <b>Do'stlarni taklif qiling</b>\n\nHar bir do'stingiz uchun <b>+50 XP</b>, do'stingizga esa <b>+20 XP</b>!\n\n"
                  f"🔗 Sizning havolangiz:\nhttps://t.me/{ctx.bot.username}?start=ref_{me['id']}\n\nTaklif qilinganlar: <b>{n}</b>", KB([BACK]))


# ───────────────────────── Kunlik eslatma va xatolar ─────────────────────────
async def daily(ctx):
    for r in db.q("SELECT id, level FROM users WHERE remind=1"):
        de, uz, ex, *_ = random.choice(VOCAB.get(r["level"]) or VOCAB["A1"])
        due = db.due_count(r["id"])
        exline = f"\n💬 <i>{esc(ex)}</i>" if ex else ""
        text = (f"☀️ <b>Xayrli tong!</b> Bugungi so'z:\n\n🇩🇪 <b>{esc(de)}</b> — {esc(uz)}{exline}\n\n"
                "🔥 Streak'ni yo'qotmang!" + (f"\n🔁 Takrorlash kutyapti: {due} ta so'z" if due else ""))
        try:
            await ctx.bot.send_message(r["id"], text, parse_mode="HTML", reply_markup=KB([[WEB]]) if WEB else home_kb())
        except Forbidden:                                   # bot bloklangan: eslatmani o'chiramiz
            db.q("UPDATE users SET remind=0 WHERE id=?", (r["id"],))
        except Exception:
            logging.warning("Eslatma yuborilmadi: %s", r["id"])
        await asyncio.sleep(0.05)                           # Telegram limitiga (≈30 xabar/soniya) tushmaslik uchun


# ───────────────────────── Lug'at-rejimi: istalgan so'zni yozing ─────────────────────────
_ART = re.compile(r"^(der|die|das)\s+", re.I)
DSYS = ("You are a German-Uzbek dictionary. For the German word given, reply in Uzbek in at most 6 short lines: "
        "article and plural (nouns) or Präsens/Perfekt forms (verbs), the Uzbek meaning, and one short German example with its Uzbek translation. "
        "If the input is not a German word, say so briefly.")


def norm(s):
    return _ART.sub("", s.strip().lower())


def find_words(q, limit=5):
    q = norm(q)
    if len(q) < 2:
        return []
    exact, part = [], []
    for lv, words in VOCAB.items():
        for i, w in enumerate(words):
            de, uz = norm(w[0]), w[1].lower()
            if q == de or q in [t.strip() for t in re.split(r"[,;]", uz)]:
                exact.append((lv, i))
            elif q in de or q in uz:
                part.append((lv, i))
    return (exact + part)[:limit]


def card(lv, i):
    w = VOCAB[lv][i]
    t = f"📖 <b>{esc(w[0])}</b>  <i>({lv})</i>\n🇺🇿 {esc(w[1])}"
    if w[2]:
        t += f"\n💬 <i>{esc(w[2])}</i>"
    if len(w) > 4 and w[4]:
        t += f"\n💡 {esc(w[4])}"
    return t


async def lookup(u, ctx):
    q = (u.message.text or "").strip()
    if not 2 <= len(q) <= 40:
        return await u.message.reply_text("Menyudan tanlang 👇", reply_markup=home_kb())
    me = me_of(u)
    hits = find_words(q)
    for lv, i in hits[:3]:
        await u.message.reply_html(card(lv, i), reply_markup=KB([[B("🔁 Takrorlashga qo'shish", callback_data=f"ad_{lv}_{i}")]]))
    if hits:
        return
    if AI and re.fullmatch(r"[A-Za-zÄÖÜäöüß\- ]{2,30}", q) and db.ai_use(me["id"], C.AI_DAILY_LIMIT):
        try:
            r = await AI.chat.completions.create(model=AI_MODEL, messages=[{"role": "system", "content": DSYS}, {"role": "user", "content": q}], timeout=30)
            return await send_long(u.effective_chat, r.choices[0].message.content, home_kb())
        except Exception:
            logging.exception("Lug'at AI xatosi")
    await u.message.reply_text("Bu so'z lug'atda topilmadi 🤷\nBoshqa so'z yozing yoki menyudan tanlang 👇", reply_markup=home_kb())


async def add_to_review(u, ctx):
    _, lv, i = u.callback_query.data.split("_")
    w = VOCAB[lv][int(i)]
    me = me_of(u)
    db.add_mistake(me["id"], w[0], w[1], w[2] or "")
    await u.callback_query.answer("Takrorlashga qo'shildi 🔁")


# ───────────────────────── Kechki streak eslatmasi ─────────────────────────
def at_risk():
    return db.q("SELECT id, streak FROM users WHERE remind=1 AND streak>=2 AND (last_day IS NULL OR last_day != ?)", (db.today(),))


async def streak_guard(ctx):
    for r in at_risk():
        try:
            await ctx.bot.send_message(r["id"], f"🔥 <b>{r['streak']} kunlik streak</b> xavf ostida!\nBugun hali mashq qilmadingiz. 5 daqiqa yetadi.", parse_mode="HTML",
                                       reply_markup=KB([[B("📚 Kun so'zi", callback_data="word"), B("🎯 Quiz", callback_data="quizmenu")]]))
        except Forbidden:
            db.q("UPDATE users SET remind=0 WHERE id=?", (r["id"],))
        except Exception:
            logging.warning("Streak eslatma yuborilmadi: %s", r["id"])
        await asyncio.sleep(0.05)


# ───────────────────────── Kunlik mini-dars (10 so'z) ─────────────────────────
def mini_first(uid):
    db.q("CREATE TABLE IF NOT EXISTS mini_done (uid INTEGER, day TEXT, PRIMARY KEY (uid, day))")
    return not db.q("SELECT 1 FROM mini_done WHERE uid=? AND day=?", (uid, db.today()))


async def mini(u, ctx):
    me = me_of(u)
    words = VOCAB.get(me["level"]) or VOCAB["A1"]
    ctx.user_data["mini"] = {"q": random.sample(words, min(10, len(words))), "i": 0, "ok": 0, "xp": 0, "first": mini_first(me["id"]), "lv": me["level"]}
    await mini_card(u, ctx, False)


async def mini_card(u, ctx, reveal):
    m = ctx.user_data.get("mini")
    if not m:
        return await show(u, "Dars topilmadi. Boshlash: /dars", KB([BACK]))
    if m["i"] >= len(m["q"]):
        return await mini_done(u, ctx)
    w = m["q"][m["i"]]
    t = f"📅 <b>Kunlik dars</b> • {m['i'] + 1}/{len(m['q'])}\n\n🇩🇪 <b>{esc(w[0])}</b>"
    if reveal:
        t += f"\n🇺🇿 {esc(w[1])}"
        t += f"\n💬 <i>{esc(w[2])}</i>" if w[2] else ""
        t += f"\n💡 {esc(w[4])}" if len(w) > 4 and w[4] else ""
    kb = KB([[B("✅ Bilaman", callback_data="mn_1"), B("❌ Takror", callback_data="mn_0")]]) if reveal else KB([[B("👁 Tarjimani ko'rish", callback_data="mn_s")]])
    await show(u, t, kb)


async def mini_ans(u, ctx):
    m, d, uid = ctx.user_data.get("mini"), u.callback_query.data, me_of(u)["id"]
    if not m:
        return await show(u, "Dars topilmadi. Boshlash: /dars", KB([BACK]))
    if d == "mn_s":
        return await mini_card(u, ctx, True)
    w = m["q"][m["i"]]
    if d == "mn_1":
        m["ok"] += 1
        mark_known(uid, m.get("lv", "A1"), w[0])
        if m["first"]:                                   # XP faqat kunning birinchi darsida (takror bosib yig'ib bo'lmaydi)
            db.add_xp(uid, 2); m["xp"] += 2
    else:
        db.add_mistake(uid, w[0], w[1], w[2] or "")
    m["i"] += 1
    await mini_card(u, ctx, False)


async def mini_done(u, ctx):
    m, uid = ctx.user_data.pop("mini"), me_of(u)["id"]
    bonus = 20 if m["first"] else 0
    if bonus:
        db.q("INSERT OR IGNORE INTO mini_done VALUES (?, ?)", (uid, db.today())); db.add_xp(uid, bonus)
    n = len(m["q"])
    t = f"🎉 <b>Dars tugadi!</b>\n\n✅ Bilganlar: <b>{m['ok']}/{n}</b>\n⭐ XP: <b>+{m['xp'] + bonus}</b>" + (" (kunlik bonus +20)" if bonus else " (XP faqat kunning 1-darsiga beriladi)")
    t += f"\n🔥 Streak: <b>{db.get(uid)['streak']} kun</b>" + ("\n\n🔁 Bilmaganlaringiz Takrorlashga qo'shildi." if m["ok"] < n else "")
    lv = m.get("lv", "A1")
    if known_n(uid, lv) >= need_for(lv) and not db.q("SELECT 1 FROM level_pass WHERE uid=? AND lv=?", (uid, lv)):
        t += f"\n\n🎓 <b>{lv} imtihoni ochiq!</b> /yol"
    await show(u, t, KB([[B("🔁 Takrorlash", callback_data="review"), B("📅 Yana dars", callback_data="mini")], [B("🗺 Daraja yo'li", callback_data="path")], BACK]))


# ───────────────────────── Daraja yo'li va imtihonlar (A1 → C1) ─────────────────────────
LVL = ["A1", "A2", "B1", "B2", "C1"]
EXAM_N = 20


def ensure_tables():
    db.q("CREATE TABLE IF NOT EXISTS known_words (uid INTEGER, lv TEXT, de TEXT, PRIMARY KEY (uid, de))")
    db.q("CREATE TABLE IF NOT EXISTS level_pass (uid INTEGER, lv TEXT, day TEXT, PRIMARY KEY (uid, lv))")


def mark_known(uid, lv, de):
    ensure_tables()
    db.q("INSERT OR IGNORE INTO known_words VALUES (?, ?, ?)", (uid, lv, de))


def known_n(uid, lv):
    ensure_tables()
    return db.q("SELECT COUNT(*) c FROM known_words WHERE uid=? AND lv=?", (uid, lv))[0]["c"]


def need_for(lv):                       # imtihon ochilishi uchun kerakli so'zlar: darajadagi so'zlarning 70%, ko'pi bilan 120 ta
    return max(1, min((7 * len(VOCAB.get(lv, [])) + 9) // 10, 120))


async def path_view(u, ctx):
    me = me_of(u)
    uid, cur = me["id"], me["level"]
    ensure_tables()
    passed = {r["lv"] for r in db.q("SELECT lv FROM level_pass WHERE uid=?", (uid,))}
    k, need = known_n(uid, cur), need_for(cur)
    chain = " → ".join(("✅" if l in passed else "▶️" if l == cur else "🔒") + l for l in LVL)
    t = f"🗺 <b>Daraja yo'li</b>\n\n{chain}\n\n<b>{cur}</b>: {bar(min(k / need, 1))} {min(k, need)}/{need} so'z"
    rows = []
    if k >= need:
        t += f"\n\n🎓 <b>{cur} imtihoni ochiq!</b> {EXAM_N} savol, o'tish: 70%."
        rows.append([B(f"📝 {cur} imtihonini boshlash", callback_data="exstart")])
    else:
        t += f"\n\nImtihon ochilishiga yana <b>{need - k}</b> ta so'z qoldi. So'zlar <i>Kunlik dars</i> (✅ Bilaman) va <i>Quiz</i> orqali o'zlashtiriladi."
    rows.append([B("📅 Kunlik dars", callback_data="mini"), B("🎯 Quiz", callback_data="quizmenu")])
    await show(u, t, KB(rows + [BACK]))


async def exam_start(u, ctx):
    me = me_of(u)
    cur = me["level"]
    if known_n(me["id"], cur) < need_for(cur):
        return await path_view(u, ctx)
    qs, seen, tries = [], set(), 0
    while len(qs) < EXAM_N and tries < 300:
        q = make_quiz(cur, ["tr", "rev", "art"][len(qs) % 3])
        tries += 1
        if q[3] not in seen:
            seen.add(q[3])
            qs.append(q)
    ctx.user_data["exam"] = {"lv": cur, "qs": qs, "i": 0, "ok": 0, "bad": []}
    await exam_q(u, ctx)


async def exam_q(u, ctx):
    e = ctx.user_data["exam"]
    text, opts = e["qs"][e["i"]][0], e["qs"][e["i"]][1]
    await show(u, f"📝 <b>{e['lv']} imtihoni</b> • {e['i'] + 1}/{len(e['qs'])}\n\n{esc(text)}",
               KB([[B(o[:60], callback_data=f"ex_{k}")] for k, o in enumerate(opts)]))


async def exam_ans(u, ctx):
    e = ctx.user_data.get("exam")
    if not e:
        return await show(u, "Imtihon topilmadi. Boshlash: /yol", KB([BACK]))
    q = e["qs"][e["i"]]
    if int(u.callback_query.data[3:]) == q[2]:
        e["ok"] += 1
    else:
        e["bad"].append(q)
    e["i"] += 1
    if e["i"] < len(e["qs"]):
        return await exam_q(u, ctx)
    await exam_end(u, ctx)


async def exam_end(u, ctx):
    e, uid = ctx.user_data.pop("exam"), me_of(u)["id"]
    n, ok, lv = len(e["qs"]), e["ok"], e["lv"]
    for q in e["bad"]:
        db.add_mistake(uid, q[3], q[4], q[5] or "")
    need = (7 * n + 9) // 10
    if ok >= need:
        first = not db.q("SELECT 1 FROM level_pass WHERE uid=? AND lv=?", (uid, lv))
        db.q("INSERT OR IGNORE INTO level_pass VALUES (?, ?, ?)", (uid, lv, db.today()))
        nxt = LVL[LVL.index(lv) + 1] if lv in LVL[:-1] else None
        if nxt:
            db.q("UPDATE users SET level=? WHERE id=?", (nxt, uid))
        if first:
            db.add_xp(uid, 100)
        t = f"🎓 <b>{lv} imtihoni topshirildi!</b>\n\n✅ {ok}/{n}" + (f"\n⭐ +100 XP\n\n🚀 Yangi daraja: <b>{nxt}</b>" if nxt else "\n\n🏆 Siz oxirgi darajani tugatdingiz!")
        kb = KB([[B("🗺 Daraja yo'li", callback_data="path"), B("📅 Dars", callback_data="mini")], BACK])
    else:
        t = f"😕 <b>{lv} imtihoni topshirilmadi</b>\n\n{ok}/{n} (kerak: {need})\nXato qilgan so'zlaringiz Takrorlashga qo'shildi. Takrorlab, qayta urinib ko'ring!"
        kb = KB([[B("🔁 Takrorlash", callback_data="review"), B("📝 Qayta urinish", callback_data="exstart")], BACK])
    await show(u, t, kb)


async def on_error(update, ctx):
    if isinstance(ctx.error, Forbidden):                    # foydalanuvchi botni bloklagan, bu normal holat
        return
    logging.error("Kutilmagan xato", exc_info=ctx.error)


async def post_init(app):
    await app.bot.set_my_commands([BotCommand("start", "Bosh menyu"), BotCommand("word", "So'z kartasi"), BotCommand("dars", "Kunlik dars"), BotCommand("yol", "Daraja yo'li"),
                                   BotCommand("quiz", "Quiz"), BotCommand("review", "Takrorlash"),
                                   BotCommand("vortrag", "Goethe B2 Vortrag"), BotCommand("stats", "Natijam"),
                                   BotCommand("top", "Reyting"), BotCommand("help", "Yordam")])
    if C.WEBAPP_URL:
        await app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp("🚀 App", WebAppInfo(url=C.WEBAPP_URL)))


def main():
    if not C.BOT_TOKEN:
        raise SystemExit("BOT_TOKEN topilmadi. .env.example faylini .env ga nusxalab, tokenni yozing.")
    db.init()
    app = Application.builder().token(C.BOT_TOKEN).post_init(post_init).build()
    for cmd, fn in [("start", start), ("dars", mini), ("yol", path_view), ("word", word), ("quiz", quiz), ("review", review), ("vortrag", vortrag),
                    ("stats", stats), ("top", top), ("help", help_), ("admin", admin)]:
        app.add_handler(CommandHandler(cmd, fn))
    for pat, fn in [("home", start), ("mini", mini), ("path", path_view), ("exstart", exam_start), ("word", word), ("quizmenu", quizmenu), ("gq", gquiz), ("stats", stats),
                    ("top", top), ("topall", top), ("levels", levels), ("ai", ai_on), ("write", write_on),
                    ("review", review), ("rv_1", review_ans), ("rv_0", review_ans), ("gram", gram), ("say", say),
                    ("invite", invite), ("settings", settings), ("remind", toggle_remind), ("vortrag", vortrag),
                    ("vr", redemittel), ("help", help_)]:
        app.add_handler(CallbackQueryHandler(fn, pattern=f"^{pat}$"))
    app.add_handler(CallbackQueryHandler(quiz, pattern=r"^quiz_(tr|rev|art)$"))
    app.add_handler(CallbackQueryHandler(setlvl, pattern="^lvl_"))
    app.add_handler(CallbackQueryHandler(gram_item, pattern=r"^g_\d+$"))
    app.add_handler(CallbackQueryHandler(vortrag, pattern=r"^vp_\d+$"))
    app.add_handler(CallbackQueryHandler(vt_topic, pattern=r"^vt_\d+$"))
    app.add_handler(CallbackQueryHandler(mini_ans, pattern=r"^mn_[s10]$"))
    app.add_handler(CallbackQueryHandler(exam_ans, pattern=r"^ex_\d$"))
    app.add_handler(CallbackQueryHandler(add_to_review, pattern=r"^ad_[A-C][12]_\d+$"))
    app.add_handler(PollAnswerHandler(poll_answer))
    app.add_handler(MessageHandler(filters.VOICE, voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))
    app.add_error_handler(on_error)
    if app.job_queue:
        app.job_queue.run_daily(daily, time=dt.time(9, 0, tzinfo=ZoneInfo(C.TZ)))
        app.job_queue.run_daily(streak_guard, time=dt.time(20, 0, tzinfo=ZoneInfo(C.TZ)))
    print("🇩🇪 DeutschPower bot ishga tushdi!")
    app.run_polling(allowed_updates=["message", "callback_query", "poll_answer"])


if __name__ == "__main__":
    main()

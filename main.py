import sys
import os
import json
import asyncio
import random
import re
import time
from collections import deque
from urllib.parse import urlsplit
from datetime import datetime, timezone
from PyQt5 import QtWidgets, QtCore, QtGui
from PyQt5.QtCore import Qt, QThread, pyqtSignal
from hydrogram import Client, filters, raw
from hydrogram.handlers import MessageHandler, EditedMessageHandler
from hydrogram.errors import FloodWait, SessionPasswordNeeded, UserAlreadyParticipant
from hydrogram.types import InlineKeyboardMarkup

if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.dirname(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DATA_DIR = os.path.join(BASE_DIR, "data")
CONFIG_FILE = os.path.join(DATA_DIR, "joiner_config.json")
os.makedirs(DATA_DIR, exist_ok=True)


# ==========================================
# 🎨 1. 커스텀 타이틀바 (VIP 대시보드 테마)
# ==========================================
class CustomTitleBar(QtWidgets.QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedHeight(50)
        self.setStyleSheet(
            "background-color: transparent; border-top-left-radius: 16px; "
            "border-top-right-radius: 16px; border-bottom: 1px solid #1e293b;"
        )

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(20, 0, 10, 0)

        lbl_logo = QtWidgets.QLabel("💎 노바 텔레그램 자동 인입기")
        lbl_logo.setStyleSheet(
            "color: #e2e8f0; font-weight: 900; font-size: 15px; "
            "letter-spacing: 1px; border: none;"
        )
        layout.addWidget(lbl_logo)
        layout.addStretch()

        btn_min = QtWidgets.QPushButton("—")
        btn_close = QtWidgets.QPushButton("✕")

        for btn in (btn_min, btn_close):
            btn.setFixedSize(36, 36)
            btn.setCursor(QtGui.QCursor(Qt.PointingHandCursor))
            layout.addWidget(btn)

        btn_min.setStyleSheet("""
            QPushButton { color: #94a3b8; background: transparent; border: none; font-weight: bold; font-size: 14px; border-radius: 8px; }
            QPushButton:hover { color: #e2e8f0; background: #334155; }
        """)
        btn_close.setStyleSheet("""
            QPushButton {
                background-color: #991b1b; color: #fca5a5; border: 1px solid #7f1d1d; border-radius: 4px; font-weight: bold;
            }
            QPushButton:hover {
                background-color: #dc2626; color: white; border: 1px solid #ef4444;
            }
        """)

        btn_min.clicked.connect(self.window().showMinimized)
        btn_close.clicked.connect(self.window().close)
        self.drag_offset = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag_offset = event.globalPos() - self.window().pos()

    def mouseMoveEvent(self, event):
        if self.drag_offset is not None and event.buttons() == Qt.LeftButton:
            self.window().move(event.globalPos() - self.drag_offset)

    def mouseReleaseEvent(self, event):
        self.drag_offset = None


# ==========================================
# ⚙️ 2. 자동 인입 백그라운드 워커
# ==========================================
class JoinWorker(QThread):
    log_signal = pyqtSignal(str)
    finished_signal = pyqtSignal()

    # 인증 메시지가 도착하는 시점을 기다리는 대기 시간 설정
    INITIAL_VERIFY_WAIT = 15.0
    FOLLOWUP_VERIFY_WAIT = 12.0
    MAX_VERIFY_WINDOW = 180.0

    # 다른 신규 입장자의 인증 버튼을 잘못 누르지 않도록 본인 대상 여부 확인
    REQUIRE_PERSONAL_TARGET = True

    VERIFY_TERMS = ("인증", "확인", "입장", "참여", "구독", "가입", "버튼", "verify", "verification", "join")
    VERIFY_BUTTONS = (
        "인증", "확인", "완료", "입장", "참여", "통과", "시작",
        "구독했습니다", "구독했어요", "구독완료", "구독 완료",
        "가입했습니다", "가입했어요", "가입완료", "가입 완료",
        "verify", "check", "confirm", "continue", "start"
    )
    CHANNEL_BUTTONS = ("채널", "구독", "가입", "join", "subscribe")
    DANGEROUS_BUTTONS = ("취소", "거절", "탈퇴", "나가기", "차단", "신고", "cancel", "reject", "leave", "report")

    def __init__(self, api_id, api_hash, links):
        super().__init__()
        self.api_id = api_id
        self.api_hash = api_hash
        self.links = links
        self._is_running = True

    def stop(self):
        self._is_running = False

    async def cancellable_sleep(self, delay):
        end_time = time.monotonic() + max(0, delay)
        while self._is_running and time.monotonic() < end_time:
            await asyncio.sleep(min(0.2, max(0.0, end_time - time.monotonic())))

    def run(self):
        try:
            if sys.platform == 'win32':
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            asyncio.run(self.auto_join())
        except Exception as e:
            self.log_signal.emit(f"❌ 작업 스레드 오류: {type(e).__name__}: {e}")
        finally:
            self.finished_signal.emit()

    @staticmethod
    def normalize_link(link):
        link = link.strip()
        if link.startswith('@'):
            return link[1:], True
        if not link.startswith(('https://', 'http://')) and 't.me/' in link:
            link = 'https://' + link
        if link.startswith(('https://', 'http://')):
            parsed = urlsplit(link)
            if parsed.hostname not in ('t.me', 'telegram.me', 'www.t.me'):
                raise ValueError("지원하지 않는 그룹 링크 도메인입니다.")
            path = parsed.path.strip('/')
            if not path:
                raise ValueError("그룹 링크가 비어 있습니다.")
            # 비공개 초대 링크(+ 또는 joinchat/)는 원본 유지
            if path.startswith('+') or path.startswith('joinchat/'):
                return link, False
            if '/' not in path and path not in ('c', 's'):
                return path, True
            raise ValueError(f"그룹 링크의 형식을 인식하지 못했습니다: {link}")
        if re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_]{4,31}', link):
            return link, True
        raise ValueError(f"지원하지 않는 링크 형식입니다: {link}")

    @staticmethod
    def _is_recent(message, joined_at):
        # 입장 직전~이후 도착한 메시지만 탐색
        msg_date = getattr(message, 'date', None)
        edit_date = getattr(message, 'edit_date', None)
        timestamps = []
        for dt in (msg_date, edit_date):
            if dt is None:
                continue
            try:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                timestamps.append(dt.timestamp())
            except (AttributeError, ValueError, TypeError):
                pass
        return bool(timestamps) and max(timestamps) >= joined_at - 3.0

    @staticmethod
    def _is_for_me(msg, me):
        if getattr(msg, 'mentioned', False):
            return True
        text = str(getattr(msg, 'text', None) or getattr(msg, 'caption', None) or '')
        username = getattr(me, 'username', None)
        if username and re.search(r'(?<!\w)@' + re.escape(username) + r'(?!\w)', text, flags=re.IGNORECASE):
            return True
        if re.search(r'(?<!\d)' + re.escape(str(me.id)) + r'(?!\d)', text):
            return True
        # 동명이인 오인식을 줄이기 위해 "이름님" 형태의 호칭만 매칭
        first_name = getattr(me, 'first_name', None)
        if first_name and len(first_name) >= 2:
            if re.search(r'(?<!\w)' + re.escape(first_name) + r'\s*님(?!\w)', text):
                return True
        for entity in ((getattr(msg, 'entities', None) or []) + (getattr(msg, 'caption_entities', None) or [])):
            user = getattr(entity, 'user', None)
            if user and getattr(user, 'id', None) == me.id:
                return True
            url = str(getattr(entity, 'url', '') or '')
            if re.search(r'tg://user\?id=' + re.escape(str(me.id)) + r'(?!\d)', url):
                return True
        replied = getattr(msg, 'reply_to_message', None)
        if replied:
            author = getattr(replied, 'from_user', None)
            if author and getattr(author, 'id', None) == me.id:
                return True
            for member in (getattr(replied, 'new_chat_members', None) or []):
                if getattr(member, 'id', None) == me.id:
                    return True
        return False

    @staticmethod
    def _is_tg_channel_url(url):
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in ('https', 'http') or parsed.hostname not in ('t.me', 'telegram.me', 'www.t.me'):
                return False
            path = parsed.path.strip('/')
            # 봇 start/댓글/웹앱 링크는 일반 채널 참가 대상에서 제외
            if not path or path.startswith(('s/', 'c/', 'share/', 'addstickers/')):
                return False
            if parsed.query and ('start=' in parsed.query or 'startapp=' in parsed.query):
                return False
            return path.startswith('+') or path.startswith('joinchat/') or '/' not in path
        except Exception:
            return False

    async def _process_verification_message(self, app, msg, me, joined_at,
                                            completed_steps, subscribed_channels):
        markup = getattr(msg, 'reply_markup', None)
        if not isinstance(markup, InlineKeyboardMarkup):
            return False, False
        if not getattr(msg, 'chat', None) or not self._is_recent(msg, joined_at):
            return False, False

        sender = getattr(msg, 'from_user', None)
        if not sender or not getattr(sender, 'is_bot', False):
            return False, False

        text = str(getattr(msg, 'text', None) or getattr(msg, 'caption', None) or '')
        rows = markup.inline_keyboard or []
        buttons = [button for row in rows for button in row]
        button_labels = ' '.join(str(getattr(b, 'text', '') or '') for b in buttons).lower()
        hint = (text + ' ' + button_labels).lower()
        if not any(term in hint for term in self.VERIFY_TERMS):
            return False, False

        targeted = self._is_for_me(msg, me)
        if not targeted and self.REQUIRE_PERSONAL_TARGET:
            self.log_signal.emit(
                f"⚠️ [{msg.chat.id}] 인증 형태 메시지 발견 (ID {msg.id}), "
                "내 계정 대상인지 확인되지 않아 자동 클릭 생략"
            )
            return False, False

        acted = False
        subscription_failed = False

        # 선행 채널 구독 버튼 처리
        for button in buttons:
            label = str(getattr(button, 'text', '') or '')
            label_lower = label.lower()
            url = getattr(button, 'url', None)
            if not url or not any(word in label_lower for word in self.CHANNEL_BUTTONS):
                continue
            if not self._is_tg_channel_url(url):
                self.log_signal.emit(f"ℹ️ [{msg.chat.id}] 직접 처리 필요한 외부/봇 링크: {label} ({url})")
                subscription_failed = True
                continue
            try:
                channel_target, is_public_channel = self.normalize_link(url)
            except ValueError as e:
                subscription_failed = True
                self.log_signal.emit(f"⚠️ [{msg.chat.id}] 구독 링크 변환 실패: {url} ({e})")
                continue
            channel_key = channel_target.lower() if is_public_channel else channel_target
            if channel_key in subscribed_channels:
                continue
            self.log_signal.emit(f"🔗 [{msg.chat.id}] '{label}' 채널 참가: {url} → {channel_target}")
            try:
                await asyncio.wait_for(app.join_chat(channel_target), timeout=20)
                subscribed_channels.add(channel_key)
                acted = True
                self.log_signal.emit(f"✅ [{msg.chat.id}] 채널 참가 성공: {channel_target}")
            except UserAlreadyParticipant:
                subscribed_channels.add(channel_key)
                acted = True
                self.log_signal.emit(f"✅ [{msg.chat.id}] 기존 구독 확인: {channel_target}")
            except Exception as e:
                subscription_failed = True
                self.log_signal.emit(
                    f"⚠️ [{msg.chat.id}] 채널 참가 실패: {channel_target} ({type(e).__name__}: {e})"
                )
                if isinstance(e, FloodWait):
                    return acted, True

        if subscription_failed:
            self.log_signal.emit(f"⚠️ [{msg.chat.id}] 구독 선행 조건 미완료. 콜백 클릭 보류")
            return acted, True

        # 인증 완료/확인 콜백 버튼 탐색
        callback_buttons = []
        for button in buttons:
            data = getattr(button, 'callback_data', None)
            if data is None:
                continue
            label = str(getattr(button, 'text', '') or '')
            lower = label.lower()
            if any(blocked in lower for blocked in self.DANGEROUS_BUTTONS):
                continue
            if any(word in lower for word in self.VERIFY_BUTTONS):
                callback_buttons.append(button)

        if not callback_buttons:
            available = [
                b for b in buttons
                if getattr(b, 'callback_data', None) is not None
                and not any(x in str(getattr(b, 'text', '') or '').lower() for x in self.DANGEROUS_BUTTONS)
            ]
            if len(available) == 1 and any(w in hint for w in ('1분', '3분', '60초', '180초', 'within', '버튼')):
                callback_buttons = available

        if callback_buttons:
            priority = (
                '구독했습니다', '구독했어요', '구독 완료', '구독완료',
                '가입했습니다', '가입했어요', '가입 완료', '가입완료',
                '인증 완료', '인증', '확인', '입장', '완료', 'verify', 'confirm'
            )
            callback_buttons.sort(key=lambda b: next(
                (i for i, p in enumerate(priority) if p in str(getattr(b, 'text', '') or '').lower()),
                len(priority)
            ))
            button = callback_buttons[0]
            label = str(getattr(button, 'text', '') or '')
            raw_data = getattr(button, 'callback_data', None)
            signature = (msg.chat.id, msg.id, str(raw_data))
            if signature not in completed_steps:
                try:
                    self.log_signal.emit(f"👆 [{msg.chat.id}] '{label}' 버튼 누르는 중...")
                    callback_bytes = (
                        raw_data.encode('utf-8') if isinstance(raw_data, str) else raw_data
                    )
                    if not isinstance(callback_bytes, bytes):
                        raise TypeError('콜백 데이터 형식이 유효하지 않습니다.')
                    peer = await asyncio.wait_for(app.resolve_peer(msg.chat.id), timeout=15)
                    self.log_signal.emit(
                        f"📡 [{msg.chat.id}] Telegram 콜백 API 전송 (메시지 {msg.id}, "
                        f"데이터 {len(callback_bytes)} bytes, 1회 시도)"
                    )
                    response = await asyncio.wait_for(
                        app.invoke(
                            raw.functions.messages.GetBotCallbackAnswer(
                                peer=peer, msg_id=msg.id, data=callback_bytes
                            ),
                            retries=1,
                            timeout=10,
                        ),
                        timeout=15,
                    )
                    completed_steps.add(signature)
                    acted = True
                    answer = getattr(response, 'message', None)
                    if answer:
                        self.log_signal.emit(f"🤖 [{msg.chat.id}] 인증봇 응답: {answer}")
                    else:
                        self.log_signal.emit(f"✅ [{msg.chat.id}] '{label}' 콜백 요청 전송됨")
                except Exception as e:
                    self.log_signal.emit(f"⚠️ [{msg.chat.id}] '{label}' 콜백 응답 오류: {type(e).__name__}: {e}")
                    self.log_signal.emit(
                        f"ℹ️ [{msg.chat.id}] 응답 오류가 나도 실제 클릭이 반영되었을 수 있으니 "
                        "중복 클릭 없이 채팅 상태를 확인하세요."
                    )
                    if isinstance(e, FloodWait):
                        return acted, True
        return acted, True

    async def handle_bot_verification(self, app, chat_id, me, joined_at, message_queue, buffer):
        self.log_signal.emit(f"🔍 [{chat_id}] 봇 인증 탐색 시작 (기본 {int(self.INITIAL_VERIFY_WAIT)}초)...")
        completed_steps = set()
        subscribed_channels = set()
        examined = set()
        actions = 0
        candidates = list(buffer)

        try:
            async for message in app.get_chat_history(chat_id, limit=30):
                candidates.append(message)
        except Exception as e:
            self.log_signal.emit(f"⚠️ [{chat_id}] 최근 메시지 조회 실패: {e}")

        async def process(message):
            nonlocal actions
            if not getattr(message, 'chat', None) or message.chat.id != chat_id:
                return False
            version = str(getattr(message, 'edit_date', None) or '')
            keyboard = getattr(getattr(message, 'reply_markup', None), 'inline_keyboard', []) or []
            signature = (
                message.id,
                version,
                str([(getattr(b, 'text', None), getattr(b, 'callback_data', None)) for r in keyboard for b in r])
            )
            if signature in examined:
                return False
            examined.add(signature)
            acted, relevant = await self._process_verification_message(
                app, message, me, joined_at, completed_steps, subscribed_channels
            )
            if acted:
                actions += 1
            return relevant

        for message in candidates:
            if not self._is_running:
                break
            await process(message)

        absolute_end = time.monotonic() + self.MAX_VERIFY_WINDOW
        idle_end = time.monotonic() + (self.FOLLOWUP_VERIFY_WAIT if actions else self.INITIAL_VERIFY_WAIT)
        while self._is_running:
            seconds = min(idle_end, absolute_end) - time.monotonic()
            if seconds <= 0:
                break
            try:
                message = await asyncio.wait_for(message_queue.get(), timeout=min(seconds, 1.0))
            except asyncio.TimeoutError:
                continue
            relevant = await process(message)
            if relevant:
                idle_end = min(absolute_end, time.monotonic() + self.FOLLOWUP_VERIFY_WAIT)

        if actions:
            self.log_signal.emit(f"✅ [{chat_id}] 인증 관련 조작 {actions}회 수행.")
        else:
            self.log_signal.emit(f"ℹ️ [{chat_id}] 수행된 인증 동작 없음")

    async def join_and_verify(self, app, target, me):
        # 입장 직후 도착하는 인증 메시지를 놓치지 않도록 join_chat 전에 핸들러 등록
        messages = asyncio.Queue(maxsize=120)
        early_messages = deque(maxlen=120)
        current_chat_id = None

        async def watch_message(client, message):
            if not getattr(message, 'chat', None):
                return
            if current_chat_id is None:
                early_messages.append(message)
            elif message.chat.id == current_chat_id:
                if messages.full():
                    try:
                        messages.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                messages.put_nowait(message)

        handler_new = app.add_handler(MessageHandler(watch_message, filters.group), group=70)
        handler_edit = app.add_handler(EditedMessageHandler(watch_message, filters.group), group=70)
        try:
            joined_at = time.time()
            joined_chat = await asyncio.wait_for(app.join_chat(target), timeout=25)
            current_chat_id = joined_chat.id
            self.log_signal.emit(f"✅ 입장 완료: {target} (채팅 ID: {current_chat_id})")
            await self.handle_bot_verification(
                app, current_chat_id, me, joined_at, messages, list(early_messages)
            )
            return joined_chat
        finally:
            try:
                app.remove_handler(*handler_new)
            except Exception:
                pass
            try:
                app.remove_handler(*handler_edit)
            except Exception:
                pass

    async def auto_join(self):
        app = Client('joiner_session', api_id=self.api_id, api_hash=self.api_hash, workdir=DATA_DIR)
        self.log_signal.emit("\n🚀 자동 인입 + 가입 후 인증 탐색 시작...")

        try:
            self.log_signal.emit("🔌 텔레그램 서버 연결 시도 중...")
            await asyncio.wait_for(app.connect(), timeout=20)
            self.log_signal.emit("✅ 서버 연결 완료!")
        except Exception as e:
            self.log_signal.emit(f"❌ 서버 연결 실패/시간초과: {type(e).__name__}: {e}")
            return

        try:
            me = await asyncio.wait_for(app.get_me(), timeout=15)
            self.log_signal.emit(f"👤 계정 인식: {me.first_name} (ID: {me.id})")

            joined_public_chats = set()
            dialog_count = 0
            try:
                self.log_signal.emit("🔍 기존 가입 방 목록 분석 중...")
                async for dialog in app.get_dialogs():
                    if not self._is_running:
                        break
                    dialog_count += 1
                    if dialog_count % 50 == 0:
                        self.log_signal.emit(f"🔍 대화 목록 스캔 중... ({dialog_count}개 확인)")
                    if dialog.chat and dialog.chat.username:
                        joined_public_chats.add(dialog.chat.username.lower())
                self.log_signal.emit(f"💡 이미 가입한 공개방 {len(joined_public_chats)}개 확인 (전체 대화 {dialog_count}개)")
            except Exception as e:
                self.log_signal.emit(f"⚠️ 기존 가입 목록 조회 오류 (무시하고 진행): {type(e).__name__}: {e}")

            total_links = len(self.links)
            for idx, link in enumerate(self.links, start=1):
                if not self._is_running:
                    self.log_signal.emit('🛑 중단 요청 감지')
                    break
                if not link.strip():
                    continue

                self.log_signal.emit(f"\n📊 [진행 상황] 총 {total_links}방 중 {idx}번째 방 진행 중 ({link.strip()})")
                try:
                    target, is_public = self.normalize_link(link)
                except ValueError as e:
                    self.log_signal.emit(f"❌ 링크 형식 오류: {e}")
                    continue

                if is_public and target.lower() in joined_public_chats:
                    self.log_signal.emit(f"⚡ [초고속 스킵] 이미 참가한 공개방: {target}")
                    continue

                while self._is_running:
                    try:
                        await self.join_and_verify(app, target, me)
                        if is_public:
                            joined_public_chats.add(target.lower())
                        delay = random.uniform(15, 35)
                        self.log_signal.emit(f"휴식: {int(delay)}초 대기...")
                        await self.cancellable_sleep(delay)
                        break
                    except UserAlreadyParticipant:
                        self.log_signal.emit(f"⏩ 이미 참가한 방 스킵: {link}")
                        if is_public:
                            joined_public_chats.add(target.lower())
                        await self.cancellable_sleep(random.uniform(2, 4))
                        break
                    except FloodWait as e:
                        wait_time = int(e.value)
                        self.log_signal.emit(f"🚨 [플러드 웨이트] 서버 제한으로 {wait_time}초 대기")
                        await self.cancellable_sleep(wait_time)
                        if not self._is_running:
                            break
                        extra_delay = random.uniform(60, 120)
                        self.log_signal.emit(f"🛡️ [계정 보호] 추가로 {int(extra_delay)}초 대기...")
                        await self.cancellable_sleep(extra_delay)
                    except OSError as e:
                        self.log_signal.emit(f"🔌 [네트워크 오류] {e} — 5초 후 재시도합니다.")
                        await self.cancellable_sleep(5)
                    except Exception as e:
                        self.log_signal.emit(f"❌ 그룹 참가/검증 실패 ({link}): {type(e).__name__}: {e}")
                        break
        except Exception as e:
            self.log_signal.emit(f"💥 치명적 실행 오류: {type(e).__name__}: {e}")
        finally:
            try:
                await asyncio.wait_for(app.disconnect(), timeout=5)
            except Exception:
                pass


# ==========================================
# 🚀 3. 메인 대시보드 UI
# ==========================================
class AutoJoinerApp(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedSize(650, 850)

        self.init_ui()
        self.load_config()
        self.check_session()

    def init_ui(self):
        self.central_widget = QtWidgets.QWidget(self)
        self.setCentralWidget(self.central_widget)
        self.central_widget.setObjectName("MainContainer")

        self.central_widget.setStyleSheet("""
            * { font-family: 'Pretendard', 'Malgun Gothic', 'Segoe UI', sans-serif; }
            QWidget#MainContainer { background-color: #0b0f19; border-radius: 16px; border: 1px solid #1e293b; }
            QLabel { color: #e2e8f0; font-size: 14px; font-weight: bold; }

            QLineEdit, QTextEdit {
                background-color: #1e293b; border: 2px solid #334155; border-radius: 8px;
                padding: 10px 12px; color: #f8fafc; font-weight: bold; font-size: 13px;
                selection-background-color: #3b82f6; selection-color: #ffffff;
            }
            QLineEdit:focus, QTextEdit:focus {
                border: 2px solid #3b82f6; background-color: #0f172a; color: #60a5fa;
            }

            QListWidget { background-color: #1e293b; border: 2px solid #334155; border-radius: 8px; color: #f8fafc; outline: none; }
            QListWidget::item { padding: 8px 10px; font-weight: bold; font-size: 13px; border-radius: 6px; margin-bottom: 4px; background-color: #1e232d; border: 1px solid #2d3748; }
            QListWidget::item:hover { background-color: #2a3140; border: 1px solid #475569; color: #e2e8f0; }
            QListWidget::item:selected { background-color: #2563eb; color: #ffffff; border: 1px solid #1d4ed8; }

            QGroupBox { border: 2px solid #334155; border-radius: 12px; margin-top: 18px; padding-top: 20px; font-weight: bold; color: #94a3b8; background-color: #0f172a; }
            QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 20px; top: 0px; background-color: #1e293b; padding: 0 12px; color: #60a5fa; font-size: 14px; letter-spacing: 1px; border-radius: 6px; }

            QPushButton {
                background-color: #1e232d; color: #94a3b8; border: 1px solid #2d3748;
                border-radius: 8px; font-size: 13px; font-weight: bold; padding: 8px;
            }
            QPushButton:hover { background-color: #2a3140; border: 1px solid #475569; color: #e2e8f0; }
            QPushButton:pressed { background-color: #1a1e27; padding-top: 10px; padding-bottom: 6px; }
            QPushButton:disabled { background-color: #0f172a; color: #334155; border: 1px solid #1e293b; }

            QPushButton#LoginBtn { background-color: #1e232d; color: #60a5fa; border: 1px solid #2d3748; border-radius: 10px; font-size: 15px; font-weight: bold; }
            QPushButton#LoginBtn:hover { background-color: #2a3140; border: 1px solid #3b82f6; color: #93c5fd; }
            QPushButton#LoginBtn:pressed { background-color: #1a1e27; padding-top: 2px; }

            QPushButton#StartBtn { background-color: #172a22; color: #4ade80; border: 1px solid #204a31; border-radius: 10px; font-size: 16px; font-weight: bold; letter-spacing: 1px; }
            QPushButton#StartBtn:hover { background-color: #1e3b2e; border: 1px solid #22c55e; color: #86efac; }
            QPushButton#StartBtn:pressed { background-color: #111f18; padding-top: 2px; }
            QPushButton#StartBtn:disabled { background-color: #0f172a; color: #334155; border: 1px solid #1e293b; }

            QPushButton#StopBtn { background-color: #2d1e23; color: #f87171; border: 1px solid #4a2d35; border-radius: 10px; font-size: 16px; font-weight: bold; letter-spacing: 1px; }
            QPushButton#StopBtn:hover { background-color: #3f2a31; border: 1px solid #ef4444; color: #fca5a5; }
            QPushButton#StopBtn:pressed { background-color: #1a1e27; padding-top: 2px; }
            QPushButton#StopBtn:disabled { background-color: #0f172a; color: #334155; border: 1px solid #1e293b; }

            QPushButton#DelBtn { background-color: #2d1e23; color: #f87171; border: 1px solid #4a2d35; border-radius: 8px; font-size: 13px; font-weight: bold; }
            QPushButton#DelBtn:hover { background-color: #3f2a31; border: 1px solid #ef4444; color: #fca5a5; }

            QPushButton#LoadTxtBtn { background-color: #1e3a8a; color: #bfdbfe; border: 1px solid #1e40af; border-radius: 8px; font-size: 13px; font-weight: bold; }
            QPushButton#LoadTxtBtn:hover { background-color: #1e40af; border: 1px solid #3b82f6; color: #ffffff; }
        """)

        main_layout = QtWidgets.QVBoxLayout(self.central_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        self.title_bar = CustomTitleBar(self)
        main_layout.addWidget(self.title_bar)

        content_layout = QtWidgets.QVBoxLayout()
        content_layout.setContentsMargins(20, 15, 20, 20)
        content_layout.setSpacing(15)

        # 1. API 및 로그인 섹션
        api_group = QtWidgets.QGroupBox("1. API 및 계정 연동 (다이얼로그 로그인)")
        api_layout = QtWidgets.QVBoxLayout(api_group)
        api_layout.setContentsMargins(15, 25, 15, 15)
        api_layout.setSpacing(12)

        row1 = QtWidgets.QHBoxLayout()
        self.inp_api_id = QtWidgets.QLineEdit()
        self.inp_api_id.setPlaceholderText("API ID (숫자)")
        self.inp_api_hash = QtWidgets.QLineEdit()
        self.inp_api_hash.setPlaceholderText("API HASH")
        self.inp_api_id.setFixedHeight(45)
        self.inp_api_hash.setFixedHeight(45)
        row1.addWidget(self.inp_api_id)
        row1.addWidget(self.inp_api_hash)
        api_layout.addLayout(row1)

        row2 = QtWidgets.QHBoxLayout()
        self.inp_phone = QtWidgets.QLineEdit()
        self.inp_phone.setPlaceholderText("전화번호 입력 (+82...)")
        self.inp_phone.setFixedHeight(45)

        self.btn_login = QtWidgets.QPushButton("텔레그램 보안 로그인")
        self.btn_login.setObjectName("LoginBtn")
        self.btn_login.setFixedHeight(45)
        self.btn_login.clicked.connect(self.start_login_sequence)

        row2.addWidget(self.inp_phone)
        row2.addWidget(self.btn_login)
        api_layout.addLayout(row2)
        content_layout.addWidget(api_group)

        # 2. 타겟 홍보방 관리 섹션
        link_group = QtWidgets.QGroupBox("2. 타겟 홍보방 링크 리스트")
        link_layout = QtWidgets.QVBoxLayout(link_group)
        link_layout.setContentsMargins(15, 25, 15, 15)
        link_layout.setSpacing(10)

        link_input_row = QtWidgets.QHBoxLayout()
        self.inp_new_link = QtWidgets.QLineEdit()
        self.inp_new_link.setPlaceholderText("https://t.me/...")
        self.inp_new_link.setFixedHeight(40)

        self.btn_add_link = QtWidgets.QPushButton("추가")
        self.btn_add_link.setFixedHeight(40)
        self.btn_add_link.setFixedWidth(60)
        self.btn_add_link.clicked.connect(self.add_link)

        self.btn_load_txt = QtWidgets.QPushButton("TXT 불러오기")
        self.btn_load_txt.setObjectName("LoadTxtBtn")
        self.btn_load_txt.setFixedHeight(40)
        self.btn_load_txt.setFixedWidth(100)
        self.btn_load_txt.clicked.connect(self.load_txt_file)

        self.btn_del_link = QtWidgets.QPushButton("선택 삭제")
        self.btn_del_link.setObjectName("DelBtn")
        self.btn_del_link.setFixedHeight(40)
        self.btn_del_link.setFixedWidth(80)
        self.btn_del_link.clicked.connect(self.del_link)

        link_input_row.addWidget(self.inp_new_link)
        link_input_row.addWidget(self.btn_add_link)
        link_input_row.addWidget(self.btn_load_txt)
        link_input_row.addWidget(self.btn_del_link)
        link_layout.addLayout(link_input_row)

        self.list_links = QtWidgets.QListWidget()
        link_layout.addWidget(self.list_links)
        content_layout.addWidget(link_group)

        # 3. 시스템 로그 섹션
        log_group = QtWidgets.QGroupBox("💻 시스템 라이브 콘솔 로그")
        log_layout = QtWidgets.QVBoxLayout(log_group)
        log_layout.setContentsMargins(15, 25, 15, 15)

        self.log_view = QtWidgets.QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setStyleSheet(
            "background-color: #090d16; color: #38bdf8; font-family: 'Consolas', monospace; "
            "font-size: 12px; border: 1px solid #1f2937; border-radius: 8px; padding: 10px;"
        )
        log_layout.addWidget(self.log_view)
        content_layout.addWidget(log_group)

        # 4. 하단 컨트롤 버튼
        bottom_layout = QtWidgets.QHBoxLayout()
        bottom_layout.setSpacing(10)

        self.btn_start = QtWidgets.QPushButton("▶ 홍보방 자동 인입 시작")
        self.btn_start.setObjectName("StartBtn")
        self.btn_start.setFixedHeight(55)
        self.btn_start.setEnabled(False)
        self.btn_start.clicked.connect(self.start_macro)

        self.btn_stop = QtWidgets.QPushButton("⏹ 인입 중단")
        self.btn_stop.setObjectName("StopBtn")
        self.btn_stop.setFixedHeight(55)
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop_macro)

        bottom_layout.addWidget(self.btn_start)
        bottom_layout.addWidget(self.btn_stop)

        content_layout.addLayout(bottom_layout)
        main_layout.addLayout(content_layout)

    # ----------------------------------------
    # 설정 로드 / 저장 / 링크 관리
    # ----------------------------------------
    def load_config(self):
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.inp_api_id.setText(str(data.get("api_id", "")))
                    self.inp_api_hash.setText(data.get("api_hash", ""))
                    self.inp_phone.setText(data.get("phone", ""))

                    for link in data.get("links", []):
                        if link.strip():
                            self.list_links.addItem(link.strip())
            except Exception:
                pass

    def save_config(self):
        links = [self.list_links.item(i).text() for i in range(self.list_links.count())]
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump({
                    "api_id": self.inp_api_id.text().strip(),
                    "api_hash": self.inp_api_hash.text().strip(),
                    "phone": self.inp_phone.text().strip(),
                    "links": links
                }, f, indent=4)
        except Exception:
            pass

    def add_link(self):
        link = self.inp_new_link.text().strip()
        if not link:
            return
        existing_links = [self.list_links.item(i).text() for i in range(self.list_links.count())]
        if link not in existing_links:
            self.list_links.addItem(link)
            self.inp_new_link.clear()
            self.save_config()
        else:
            QtWidgets.QMessageBox.warning(self, "중복", "이미 리스트에 존재하는 링크입니다.")

    def del_link(self):
        current_row = self.list_links.currentRow()
        if current_row >= 0:
            self.list_links.takeItem(current_row)
            self.save_config()

    def load_txt_file(self):
        file_path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "메모장 파일 불러오기", "", "Text Files (*.txt);;All Files (*)"
        )
        if not file_path:
            return

        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                lines = f.readlines()
        except UnicodeDecodeError:
            try:
                with open(file_path, 'r', encoding='cp949') as f:
                    lines = f.readlines()
            except Exception as e:
                return QtWidgets.QMessageBox.critical(self, "파일 읽기 실패", f"파일을 읽는 중 오류가 발생했습니다:\n{str(e)}")
        except Exception as e:
            return QtWidgets.QMessageBox.critical(self, "파일 읽기 실패", f"파일을 읽는 중 오류가 발생했습니다:\n{str(e)}")

        added_count = 0
        existing_links = [self.list_links.item(i).text() for i in range(self.list_links.count())]

        for line in lines:
            link = line.strip()
            if link and link not in existing_links:
                self.list_links.addItem(link)
                existing_links.append(link)
                added_count += 1

        if added_count > 0:
            self.save_config()
            self.log(f"📁 텍스트 파일에서 {added_count}개의 링크를 성공적으로 불러왔습니다.")
            QtWidgets.QMessageBox.information(self, "불러오기 완료", f"총 {added_count}개의 링크가 성공적으로 추가되었습니다.")
        else:
            QtWidgets.QMessageBox.warning(self, "불러오기 결과", "추가할 새로운 링크가 없거나 파일이 비어있습니다.")

    def check_session(self):
        if os.path.exists(os.path.join(DATA_DIR, "joiner_session.session")):
            self.log("✅ 기존 로그인 세션이 발견되었습니다. 바로 인입 시작이 가능합니다.")
            self.btn_start.setEnabled(True)

    def log(self, text):
        time_str = datetime.now().strftime("%H:%M:%S")
        if text.startswith("\n"):
            clean_text = text.lstrip('\n')
            formatted_text = f"\n[{time_str}] {clean_text}"
        else:
            formatted_text = f"[{time_str}] {text}"

        self.log_view.append(formatted_text)
        self.log_view.verticalScrollBar().setValue(self.log_view.verticalScrollBar().maximum())

    # ----------------------------------------
    # 다이얼로그 로그인 로직
    # ----------------------------------------
    async def perform_full_login(self, phone, api_id, api_hash):
        app = Client("joiner_session", api_id=api_id, api_hash=api_hash, workdir=DATA_DIR)
        self.log("🔌 텔레그램 서버 연결 시도 중...")
        await asyncio.wait_for(app.connect(), timeout=15)
        try:
            self.log("텔레그램 서버로 인증번호 발송 요청 중...")
            sent = await asyncio.wait_for(app.send_code(phone), timeout=15)

            code, ok = QtWidgets.QInputDialog.getText(
                self, "인증번호 입력", f"{phone} 계정으로 전송된\n숫자 인증번호를 입력하세요:"
            )
            if not ok or not code.strip():
                raise ValueError("인증번호 입력이 취소되었습니다.")

            try:
                self.log("로그인 승인 진행 중...")
                await asyncio.wait_for(
                    app.sign_in(phone, sent.phone_code_hash, code.strip()), timeout=15
                )
            except SessionPasswordNeeded:
                self.log("🔒 2단계 인증(비밀번호)이 감지되었습니다.")
                pwd, ok = QtWidgets.QInputDialog.getText(
                    self,
                    "2단계 인증 필요",
                    "해당 계정은 2단계 보안이 설정되어 있습니다.\n텔레그램 암호를 입력해주세요:",
                    QtWidgets.QLineEdit.Password,
                )
                if not ok or not pwd.strip():
                    raise ValueError("2단계 암호 입력이 취소되었습니다.")

                await asyncio.wait_for(app.check_password(pwd.strip()), timeout=15)
        finally:
            try:
                await asyncio.wait_for(app.disconnect(), timeout=5)
            except Exception:
                pass

    def start_login_sequence(self):
        self.save_config()
        phone = self.inp_phone.text().strip()
        api_id_str = self.inp_api_id.text().strip()
        api_hash = self.inp_api_hash.text().strip()

        if not all([api_id_str, api_hash, phone]):
            return QtWidgets.QMessageBox.warning(self, "입력 오류", "API ID, HASH, 전화번호를 모두 입력해주세요.")

        try:
            api_id = int(api_id_str)
        except ValueError:
            return QtWidgets.QMessageBox.warning(self, "입력 오류", "API ID는 숫자만 입력해야 합니다.")

        self.btn_login.setText("텔레그램 보안 연결 중...")
        self.btn_login.setEnabled(False)
        QtWidgets.QApplication.processEvents()

        try:
            if sys.platform == 'win32':
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            asyncio.run(self.perform_full_login(phone, api_id, api_hash))
            QtWidgets.QMessageBox.information(self, "로그인 성공", "계정 연동이 완벽하게 완료되었습니다!")
            self.log("✅ 로그인 성공! 이제 세션이 유지되며 인입 시작이 가능합니다.")
            self.btn_start.setEnabled(True)
        except asyncio.TimeoutError:
            QtWidgets.QMessageBox.critical(
                self, "로그인 실패", "텔레그램 서버 응답 시간이 초과되었습니다.\n네트워크 상태나 세션 파일을 확인해주세요."
            )
            self.log("❌ 로그인 실패: 서버 응답 시간 초과 (Timeout)")
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "로그인 실패", f"오류가 발생했습니다:\n{type(e).__name__}: {str(e)}")
            self.log(f"❌ 로그인 실패: {type(e).__name__}: {str(e)}")
        finally:
            self.btn_login.setText("텔레그램 보안 로그인")
            self.btn_login.setEnabled(True)

    # ----------------------------------------
    # 자동 인입기 작동 및 중단 제어
    # ----------------------------------------
    def start_macro(self):
        self.save_config()
        links = [self.list_links.item(i).text() for i in range(self.list_links.count())]

        if not links:
            return QtWidgets.QMessageBox.warning(self, "경고", "추가된 타겟 홍보방 링크가 없습니다.")

        try:
            api_id = int(self.inp_api_id.text().strip())
        except ValueError:
            return QtWidgets.QMessageBox.warning(self, "경고", "API ID 설정이 올바르지 않습니다.")

        self.btn_start.setEnabled(False)
        self.btn_start.setText("⏳ 인입 작업 진행 중...")
        self.btn_stop.setEnabled(True)

        self.join_worker = JoinWorker(api_id, self.inp_api_hash.text().strip(), links)
        self.join_worker.log_signal.connect(self.log)
        self.join_worker.finished_signal.connect(self.on_macro_finished)
        self.join_worker.start()

    def stop_macro(self):
        if hasattr(self, 'join_worker') and self.join_worker.isRunning():
            self.log("⚠️ 중단 신호 전송 완료... 현재 작업을 안전하게 종료하는 중입니다.")
            self.btn_stop.setEnabled(False)
            self.btn_stop.setText("종료 대기 중...")
            self.join_worker.stop()

    def on_macro_finished(self):
        self.log("✅ 인입 스크립트가 안전하게 종료되었습니다.")
        self.btn_start.setEnabled(True)
        self.btn_start.setText("▶ 홍보방 자동 인입 시작")
        self.btn_stop.setEnabled(False)
        self.btn_stop.setText("⏹ 인입 중단")


if __name__ == "__main__":
    QtWidgets.QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QtWidgets.QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    app = QtWidgets.QApplication(sys.argv)

    font = QtGui.QFont("Pretendard", 10)
    font.setStyleStrategy(QtGui.QFont.PreferAntialias)
    app.setFont(font)

    win = AutoJoinerApp()
    win.show()
    sys.exit(app.exec_())

"""Request screen guidance on this call's own device; never controls input."""
import json
import logging
import asyncio
import re
import secrets
import time

_LOGGER = logging.getLogger('voice-agent.device-help')


def device_help_action(transcript):
    if not isinstance(transcript, str) or len(transcript) > 180:
        return None
    text = ' '.join(re.sub(r"[^\w\sʼ’'-]", ' ', transcript.casefold()).split())
    text = re.sub(r'^(?:будь ласка|please) | (?:будь ласка|please)$', '', text).strip()
    device = r"(?: моїм (?:пристроєм|престроєм|девайсом|телефоном|комп.?ютером))?"
    mode = r'(?:керування|допомоги з екраном)'
    if re.fullmatch(rf'(?:(?:перейди|перейдіть) (?:в|у)|увімкни|увімкніть|запусти) режим {mode}{device}', text) or text in {
        'switch to device control mode', 'enter device control mode', 'start screen guidance'}:
        return True
    if re.fullmatch(rf'(?:(?:вийди|вийдіть) з режиму|(?:вимкни|вимкніть|зупини) режим) {mode}{device}', text) or text in {
        'зупини показ екрана', 'припини показ екрана', 'повернися до звичайного режиму',
        'exit device control mode', 'stop screen guidance', 'stop screen sharing'}:
        return False
    return None


class DeviceHelpController:
    def __init__(self, room, session, participant_identity):
        self.room, self.session, self.owner = room, session, participant_identity
        self.pending = {}
        self.tasks = set()
        self.closed = False
        self.turn_action = None
        room.on('data_received', self.receive)
        if hasattr(session, 'on'):
            session.on('user_input_transcribed', self.observe)

    def observe(self, event):
        if not event.transcript:
            self.turn_action = None
            return
        if not event.is_final or self.closed:
            return
        action = device_help_action(event.transcript)
        if action is not None and action != self.turn_action:
            self.turn_action = action
            self.schedule(self.request(action))

    def schedule(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def publish(self, payload, request_id, action):
        try:
            await asyncio.wait_for(self.room.local_participant.publish_data(payload, reliable=True,
                topic='device-help', destination_identities=[self.owner]), timeout=10)
            _LOGGER.info('Screen guidance request published: %s', action)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.pending.pop(request_id, None)
            _LOGGER.warning('Screen guidance request could not be delivered.')

    async def request(self, enabled):
        if self.closed:
            return 'Розмову вже завершено.'
        if not self.owner:
            return 'Режим доступний лише в особистому дзвінку з пристроєм користувача.'
        self.pending = {key: value for key, value in self.pending.items() if value[1] > time.monotonic()}
        if self.pending and enabled:
            return 'Попередній запит ще очікує відповіді. Не кажи, що екран уже видно.'
        if not enabled and any(value[0] == 'stop' for value in self.pending.values()):
            return 'Показ екрана вже вимикається. Дочекайся підтвердження пристрою.'
        if not enabled:
            self.pending.clear()
        request_id = secrets.token_hex(16)
        action = 'start' if enabled else 'stop'
        self.turn_action = enabled
        self.pending[request_id] = (action, time.monotonic() + 240)
        _LOGGER.info('Screen guidance request: %s', action)
        # Do not hold the model's function turn while waiting for a data-channel acknowledgement.
        self.schedule(self.publish(json.dumps(dict(source='voice-agent', type='device-help.request',
            id=request_id, action=action)), request_id, action))
        return ('Запит надіслано на поточний пристрій. Попроси підтвердити показ у Поруч та системний дозвіл. Екран буде видно учасникам цієї розмови. '
                'Поки підтвердження немає, не кажи, що бачиш екран. Якщо запит не з’явився, потрібна нова версія Поруч.'
                if enabled else 'Запит зупинення показу надіслано. Дочекайся підтвердження; голосовий дзвінок не завершується.')

    def receive(self, packet):
        if getattr(packet, 'topic', None) == 'device-help':
            _LOGGER.info('Screen guidance response received: owner=%s pending=%d',
                         getattr(getattr(packet, 'participant', None), 'identity', None) == self.owner, len(self.pending))
        if getattr(packet, 'topic', None) != 'device-help' or getattr(getattr(packet, 'participant', None), 'identity', None) != self.owner:
            return
        data = getattr(packet, 'data', b'')
        if len(data) > 2048:
            return
        try:
            value = json.loads(data)
        except (ValueError, TypeError):
            return
        if not isinstance(value, dict) or value.get('source') != 'poruch-client' or value.get('type') != 'device-help.status':
            return
        if not isinstance(value.get('id'), str) or not isinstance(value.get('status'), str):
            return
        pending = self.pending.get(value.get('id'))
        status = value.get('status')
        if not pending or pending[1] < time.monotonic() or status not in {'active', 'stopped', 'declined', 'error'}:
            return
        if status == 'active' and pending[0] != 'start' or status == 'stopped' and pending[0] != 'stop':
            return
        self.pending.pop(value['id'], None)
        _LOGGER.info('Screen guidance response accepted: %s', status)
        messages = {
            'active': 'Пристрій підтвердив показ екрана. Коротко скажи, що режим допомоги з екраном увімкнено. Описуй лише справді отримані кадри. Це не камера. Ти не натискаєш кнопки й не вводиш дані, лише пояснюєш користувачу.',
            'stopped': 'Пристрій підтвердив зупинення показу. Коротко скажи, що режим допомоги з екраном вимкнено. Звичайна розмова триває; камера сама не вмикається.',
            'declined': 'Користувач не підтвердив показ екрана. Коротко скажи, що режим не ввімкнено. Не повторюй запит без нового прохання.',
            'error': 'Пристрій не зміг увімкнути показ екрана. Коротко скажи про це й запропонуй перевірити дозвіл екрана у Поруч. Голосова розмова триває.',
        }
        try:
            self.session.generate_reply(instructions=messages[status])
        except Exception:
            _LOGGER.warning('Screen guidance status could not be spoken.')

    async def aclose(self):
        self.closed = True
        self.pending.clear()
        self.room.off('data_received', self.receive)
        if hasattr(self.session, 'off'):
            self.session.off('user_input_transcribed', self.observe)
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

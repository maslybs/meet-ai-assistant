"""Short greetings selected from this verified profile, not room participant labels."""
import secrets
from typing import Any, Callable, Optional


def address_name(name: str, language: str) -> str:
    if language == 'en':
        return name
    # Prefer unchanged names to guessing an unfamiliar declension.
    known = {'Богдан': 'Богдане', 'Іван': 'Іване', 'Олег': 'Олеже', 'Сергій': 'Сергію',
             'Андрій': 'Андрію', 'Олексій': 'Олексію', 'Юрій': 'Юрію', 'Василь': 'Василю',
             'Олександр': 'Олександре', 'Дмитро': 'Дмитре', 'Петро': 'Петре', 'Павло': 'Павле',
             'Микола': 'Миколо', 'Максим': 'Максиме', 'Роман': 'Романе', 'Тарас': 'Тарасе',
             'Ганна': 'Ганно', 'Анна': 'Анно', 'Олена': 'Олено', 'Ірина': 'Ірино',
             'Марія': 'Маріє', 'Наталія': 'Наталіє', 'Юлія': 'Юліє', 'Ольга': 'Ольго',
             'Тетяна': 'Тетяно', 'Катерина': 'Катерино', 'Софія': 'Софіє'}
    return known.get(name, name)


class Greeting:
    def __init__(self, text: str, delivered: Optional[Callable[[], None]] = None):
        self.text = text
        self.delivered = delivered


def make_greeting(*, language: str, mode: Any = None, memory: Any = None) -> Greeting:
    english = language == 'en'
    if mode == 'resume':
        return Greeting("I'm back. Listening to you." if english else 'Я знову тут. Слухаю вас.')
    state = memory.greeting_state() if memory is not None else {'introduced': False, 'name': '', 'last_variant': -1}
    name = address_name(state['name'], language)
    variant, asks_name = -1, False
    if name:
        variants = [f'Hi, {name}! How can I help?', f'Hello, {name}! Good to hear you. What shall we do?',
                    f'Hi, {name}! What can I help you with today?'] if english else [
                    f'Привіт, {name}! Чим можу допомогти?', f'Привіт, {name}! Рада вас чути. Що сьогодні зробимо?',
                    f'Вітаю, {name}! З чим допомогти сьогодні?']
        variant = secrets.choice([i for i in range(len(variants)) if i != state['last_variant']])
        text = variants[variant]
    elif state['introduced']:
        text = 'Hi! Good to hear you. How can I help?' if english else 'Привіт! Рада вас чути. Чим можу допомогти?'
        # Existing conversations from before this feature get one chance to supply a name.
        if state['last_variant'] == -1:
            text = 'Hi! What should I call you?' if english else 'Привіт! Як до вас звертатися?'
            asks_name = True
        variant = 0
    else:
        text = ("Hi! I'm Hanna. I can find information and news, describe what your camera shows, and play audio, pause it or change the volume. "
                if english else 'Привіт! Я Ганна. Можу знайти інформацію й новини, описати те, що показує камера, та ввімкнути аудіо, поставити його на паузу чи змінити гучність. ')
        if memory is not None:
            text += 'I can also remember what you tell me for future conversations. ' if english else 'Також можу пам’ятати важливе для наступних розмов. '
        text += 'What should I call you?' if english else 'Як до вас звертатися?'
        asks_name = True
        variant = 0
    delivered = (lambda: memory.greeting_delivered(variant, asks_name=asks_name)) if memory is not None else None
    return Greeting(text, delivered)

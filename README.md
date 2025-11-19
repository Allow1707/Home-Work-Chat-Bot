# Home-Work-Chat-Bot

## Деплой

* Установим Git и обновим компоненты системы
```bash
sudo apt update
sudo apt install git
sudo apt install -y python3 python3-venv python3-pip
sudo apt install -y screen
```

* Проверяем версю Python:
```bash
python3 --version
```

* Клонируем репозиторий с ботом на сервер:
```bash
git clone https://github.com/Allow1707/Home-Work-Chat-Bot.git
```

* Переходим в папку проекта:
```bash
cd Home-Work-Chat-Bot
```

* Создаём и активируем виртуальное окружение
```bash
python3 -m venv venv
source venv/bin/activate
```

* Устанавливаем зависимости
```bash
pip install --upgrade pip
pip install -r requirements.txt
```

* Создаём .env
```bash
nano .env
BOT_TOKEN=
DB_PATH=
ADMIN_IDS=
```

Сохраняем:
Ctrl+O → Enter → Ctrl+X.

* Чтобы бот не падал после выхода из сервера
```bash
screen -S homework-bot
cd ~/Home-Work-Chat-Bot
source venv/bin/activate
python3 bot.py
```

* Отсоединиться от сессии: Ctrl+A, затем D.
Вернуться:
```bash
screen -r homework-bot
```

## Обновление

* Заходим в папку проекта на сервере
```bash
cd ~/Home-Work-Chat-Bot
```

* Тянем свежий код из GitHub
```bash
git pull
```

* Обновляем зависимости
```bash
source venv/bin/activate
pip install -r requirements.txt
```

* Перезапускаем бота
```bash
screen -r homework-bot
python3 bot.py
```

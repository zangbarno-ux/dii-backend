# ------------------------------------------------------------------
# 1. Monkey patch eventlet AVANT tout autre import
# ------------------------------------------------------------------
import eventlet
eventlet.monkey_patch()
# ------------------------------------------------------------------
import secrets
import os
from werkzeug.utils import secure_filename
from flask import send_from_directory
import json
import random
import re
import sqlite3
import hashlib
from datetime import datetime, timedelta
from functools import wraps

from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_socketio import SocketIO, emit
from dotenv import load_dotenv

import requests

load_dotenv()

# ------------------------------------------------------------------
# 2. Tentative d'import de Google Gemini (optionnel)
# ------------------------------------------------------------------
GEMINI_AVAILABLE = False
try:
    import google.generativeai as genai
    GEMINI_AVAILABLE = True
    print("✅ Gemini importé avec succès")
except ImportError as e:
    print(f"❌ Erreur lors de l'import de google-generativeai : {e}")
    GEMINI_AVAILABLE = False

# ------------------------------------------------------------------
# 3. Initialisation de l'application
# ------------------------------------------------------------------
app = Flask(__name__)
app.config['SECRET_KEY'] = 'dii-secret-key-2024'
CORS(app, resources={r"/*": {"origins": "*"}})
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='eventlet')

# ------------------------------------------------------------------
# 4. Base de données SQLite
# ------------------------------------------------------------------
UPLOAD_FOLDER = 'frontend/uploads'
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif'}
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def init_db():
    conn = sqlite3.connect('users.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password TEXT NOT NULL,
        email TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS user_progress (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        data_key TEXT NOT NULL,
        data_value TEXT,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users (id),
        UNIQUE(user_id, data_key)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS user_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        token TEXT UNIQUE NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users (id)
    )''')
    try:
        c.execute("ALTER TABLE users ADD COLUMN profile_picture TEXT DEFAULT 'default_avatar.png'")
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e):
            raise
    conn.commit()
    conn.close()

init_db()

def hash_password(password):
    return hashlib.sha256(password.encode()).hexdigest()

def create_token(user_id):
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now() + timedelta(days=30)
    conn = sqlite3.connect('users.db')
    c = conn.cursor()
    try:
        c.execute("INSERT INTO user_sessions (user_id, token, expires_at) VALUES (?, ?, ?)",
                  (user_id, token, expires_at))
        conn.commit()
    except sqlite3.OperationalError as e:
        print(f"Erreur insertion token: {e}")
        c.execute('''CREATE TABLE IF NOT EXISTS user_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            token TEXT UNIQUE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )''')
        c.execute("INSERT INTO user_sessions (user_id, token, expires_at) VALUES (?, ?, ?)",
                  (user_id, token, expires_at))
        conn.commit()
    conn.close()
    return token

def get_user_id_from_token(token):
    conn = sqlite3.connect('users.db')
    c = conn.cursor()
    c.execute("DELETE FROM user_sessions WHERE expires_at <= ?", (datetime.now(),))
    conn.commit()
    c.execute("SELECT user_id FROM user_sessions WHERE token = ?", (token,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else None

def cleanup_expired_tokens():
    conn = sqlite3.connect('users.db')
    c = conn.cursor()
    c.execute("DELETE FROM user_sessions WHERE expires_at <= ?", (datetime.now(),))
    conn.commit()
    conn.close()

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Token manquant"}), 401
        token = auth_header.split(' ')[1]
        user_id = get_user_id_from_token(token)
        if not user_id:
            return jsonify({"error": "Token invalide"}), 401
        request.user_id = user_id
        return f(*args, **kwargs)
    return decorated_function

# ------------------------------------------------------------------
# 5. Chargement des données – recherche de plusieurs noms possibles
# ------------------------------------------------------------------
data_dir = os.path.join(os.path.dirname(__file__), 'data')
possible_words_files = ['dii_words.json', 'di_words.json']
possible_phrases_files = ['dii_phrases.json', 'di_phrases.json']

raw_words = []
for fname in possible_words_files:
    try:
        with open(os.path.join(data_dir, fname), 'r', encoding='utf-8') as f:
            raw_words = json.load(f)
        print(f"{len(raw_words)} mots chargés depuis {fname}")
        break
    except FileNotFoundError:
        continue
if not raw_words:
    print("ERREUR : fichier de mots non trouvé (dii_words.json ou di_words.json)")

raw_phrases = []
for fname in possible_phrases_files:
    try:
        with open(os.path.join(data_dir, fname), 'r', encoding='utf-8') as f:
            raw_phrases = json.load(f)
        print(f"{len(raw_phrases)} phrases chargées depuis {fname}")
        break
    except FileNotFoundError:
        continue
if not raw_phrases:
    print("ERREUR : fichier de phrases non trouvé (dii_phrases.json ou di_phrases.json)")

# ------------------------------------------------------------------
# 6. Transformation des mots pour le frontend
# ------------------------------------------------------------------
WORDS = []
for idx, item in enumerate(raw_words):
    word = {
        'id': idx + 1,
        'mot': item.get('dii', item.get('mot', '?')),
        'phonetique': item.get('phonetique', ''),
        'sens': [item.get('francais', item.get('traduction', '?'))],
        'traduction': item.get('francais', item.get('traduction', '?')),
        'ton': 'inconnu',
        'categorie': 'mot',
        'exemple': '',
        'audio': item.get('audio', '')
    }
    WORDS.append(word)

# ------------------------------------------------------------------
# 7. Transformation des phrases (déjà sous forme correcte)
# ------------------------------------------------------------------
PHRASES = raw_phrases

# ------------------------------------------------------------------
# 8. Chargement du dictionnaire complet (dii_dictionary.json)
# ------------------------------------------------------------------
DICT_FILE = os.path.join(data_dir, 'dii_dictionary.json')
DICTIONARY = []
if os.path.exists(DICT_FILE):
    with open(DICT_FILE, 'r', encoding='utf-8') as f:
        DICTIONARY = json.load(f)
    print(f"✅ Dictionnaire chargé : {len(DICTIONARY)} entrées")
else:
    print("⚠️ Fichier dii_dictionary.json introuvable, le chatbot utilisera seulement le lexique de base")

def search_dictionary(query):
    """Recherche dans le dictionnaire complet et retourne une réponse formatée"""
    query_lower = query.lower().strip()
    for entry in DICTIONARY:
        mot = entry.get('mot')
        if not mot:
            continue
        if mot.lower() == query_lower:
            return format_dictionary_entry(entry)
        for sense in entry.get('sens', []):
            if query_lower in sense.lower():
                return format_dictionary_entry(entry)
    return None

def format_dictionary_entry(entry):
    mot = entry.get('mot', '?')
    phon = f" ({entry.get('phonetique', '')})" if entry.get('phonetique') else ""
    ton = f" – Ton : {entry.get('ton', '')}" if entry.get('ton') else ""
    cat = f" [{entry.get('categorie', '')}]" if entry.get('categorie') else ""
    senses = "\n".join([f"  • {s}" for s in entry.get('sens', [])])
    example = f"\n📖 Exemple : « {entry.get('exemple', '')} »" if entry.get('exemple') else ""
    example_trans = f"\n   → {entry.get('traduction_exemple', '')}" if entry.get('traduction_exemple') else ""
    return f"**{mot}{phon}{cat}{ton}**\n{senses}{example}{example_trans}"

def get_dictionary_context(query, max_entries=5):
    """Retourne quelques entrées du dictionnaire pour aider Ollama (aléatoire pour l'instant)"""
    if not DICTIONARY:
        return "Aucune information disponible."
    sample = random.sample(DICTIONARY, min(max_entries, len(DICTIONARY)))
    context = ""
    for entry in sample:
        context += f"- {entry.get('mot', '?')} : {entry.get('sens', ['?'])[0]}\n"
    return context

# ------------------------------------------------------------------
# 9. Stockage en mémoire (démo)
# ------------------------------------------------------------------
users_progress = {}
live_connections = []

# ------------------------------------------------------------------
# 10. Fonctions utilitaires pour le quiz
# ------------------------------------------------------------------
def generate_completion_question():
    if not PHRASES:
        return None
    phrase = random.choice(PHRASES)
    dii_text = phrase['dii']
    words = dii_text.split()
    if len(words) < 3:
        return None
    idx = random.randint(1, len(words)-2)
    target_word = words[idx]
    words[idx] = '_____'
    question_text = ' '.join(words)
    other_words = random.sample([w['mot'] for w in WORDS if w['mot'] != target_word], min(3, len(WORDS)-1))
    options = [target_word] + other_words
    random.shuffle(options)
    return {
        "type": "completion",
        "question": f"Complétez la phrase : {question_text}",
        "correct": target_word,
        "options": options,
        "original": dii_text
    }

def generate_quiz_by_mode(mode, count=5, priority_audios=None):
    questions = []
    used_audios = set()
    if priority_audios:
        for audio in priority_audios:
            word = next((w for w in WORDS if w.get('audio') == audio), None)
            if word and word['audio'] not in used_audios:
                wrong = random.sample([w for w in WORDS if w['id'] != word['id']], min(3, len(WORDS)-1))
                options = [word['sens'][0]] + [w['sens'][0] for w in wrong]
                random.shuffle(options)
                questions.append({
                    "type": "word",
                    "question": f"Que signifie '{word['mot']}' ({word['phonetique']}) ?",
                    "correct": word['sens'][0],
                    "options": options
                })
                used_audios.add(audio)
                continue
            phrase = next((p for p in PHRASES if p.get('audio') == audio), None)
            if phrase and phrase['audio'] not in used_audios:
                wrong = random.sample([p for p in PHRASES if p['audio'] != phrase['audio']], min(3, len(PHRASES)-1))
                options = [phrase['francais']] + [p['francais'] for p in wrong]
                random.shuffle(options)
                questions.append({
                    "type": "phrase",
                    "question": f"Que signifie cette phrase ?<br>\"{phrase['dii']}\"",
                    "correct": phrase['francais'],
                    "options": options
                })
                used_audios.add(audio)
        if len(questions) > count:
            questions = questions[:count]
    remaining = count - len(questions)
    if remaining > 0:
        random_questions = generate_random_questions(remaining, exclude_audios=used_audios)
        questions.extend(random_questions)
    random.shuffle(questions)
    return questions

def generate_random_questions(n, exclude_audios=None):
    exclude = exclude_audios or set()
    questions = []
    n_words = n // 3
    n_phrases = n // 3
    n_comp = n - n_words - n_phrases
    available_words = [w for w in WORDS if w.get('audio') not in exclude]
    if available_words:
        for _ in range(min(n_words, len(available_words))):
            word = random.choice(available_words)
            wrong = random.sample([w for w in WORDS if w['id'] != word['id']], min(3, len(WORDS)-1))
            options = [word['sens'][0]] + [w['sens'][0] for w in wrong]
            random.shuffle(options)
            questions.append({
                "type": "word",
                "question": f"Que signifie '{word['mot']}' ({word['phonetique']}) ?",
                "correct": word['sens'][0],
                "options": options
            })
    available_phrases = [p for p in PHRASES if p.get('audio') not in exclude]
    if available_phrases:
        for _ in range(min(n_phrases, len(available_phrases))):
            phrase = random.choice(available_phrases)
            wrong = random.sample([p for p in PHRASES if p['audio'] != phrase['audio']], min(3, len(PHRASES)-1))
            options = [phrase['francais']] + [p['francais'] for p in wrong]
            random.shuffle(options)
            questions.append({
                "type": "phrase",
                "question": f"Que signifie cette phrase ?<br>\"{phrase['dii']}\"",
                "correct": phrase['francais'],
                "options": options
            })
    for _ in range(n_comp):
        comp = generate_completion_question()
        if comp:
            questions.append(comp)
    random.shuffle(questions)
    return questions

# ------------------------------------------------------------------
# 11. Routes API existantes (inchangées)
# ------------------------------------------------------------------
@app.route('/')
def home():
    return jsonify({"message": "API DiiLearn WOW", "status": "online"})

@app.route('/api/words', methods=['GET'])
def get_words():
    return jsonify(WORDS)

@app.route('/api/phrases', methods=['GET'])
def get_phrases():
    theme = request.args.get('theme')
    if theme:
        filtered = [p for p in PHRASES if p.get('theme') == theme]
        return jsonify(filtered)
    return jsonify(PHRASES)

@app.route('/api/word/<int:word_id>', methods=['GET'])
def get_word(word_id):
    word = next((w for w in WORDS if w['id'] == word_id), None)
    if word:
        return jsonify(word)
    return jsonify({"error": "Mot non trouvé"}), 404

@app.route('/api/search/<query>', methods=['GET'])
def search_words(query):
    query_lower = query.lower()
    results = []
    for word in WORDS:
        if (query_lower in word['mot'].lower() or
            any(query_lower in s.lower() for s in word['sens']) or
            query_lower in word['traduction'].lower()):
            results.append(word)
    return jsonify(results)

@app.route('/api/quiz/generate', methods=['GET'])
def generate_quiz():
    mode = request.args.get('mode', 'standard')
    count = int(request.args.get('count', 5))
    questions = generate_quiz_by_mode(mode, count)
    return jsonify(questions)

@app.route('/api/quiz/prioritized', methods=['POST'])
def generate_prioritized_quiz():
    data = request.json
    priority_audios = data.get('priority', [])
    count = data.get('count', 5)
    questions = generate_quiz_by_mode('standard', count, priority_audios)
    return jsonify(questions)

@app.route('/api/progress', methods=['POST'])
def update_progress():
    data = request.json
    user_id = data.get('user_id', 'default_user')
    if user_id not in users_progress:
        users_progress[user_id] = {
            'words_learned': [],
            'score': 0,
            'quizzes_completed': 0,
            'last_active': datetime.now().isoformat()
        }
    if 'word_id' in data:
        if data['word_id'] not in users_progress[user_id]['words_learned']:
            users_progress[user_id]['words_learned'].append(data['word_id'])
            users_progress[user_id]['score'] += 10
    if 'quiz_completed' in data:
        users_progress[user_id]['quizzes_completed'] += 1
        users_progress[user_id]['score'] += 50
    users_progress[user_id]['last_active'] = datetime.now().isoformat()
    return jsonify(users_progress[user_id])

@app.route('/api/target_tones', methods=['GET'])
def get_target_tones():
    try:
        with open(os.path.join(data_dir, 'target_tones.json'), 'r', encoding='utf-8') as f:
            tones = json.load(f)
        return jsonify(tones)
    except FileNotFoundError:
        return jsonify({}), 404

# ------------------------------------------------------------------
# 12. Assistant conversationnel multilingue (Ollama + fallback)
# ------------------------------------------------------------------
def get_fallback_response(user_message, locale='fr'):
    msg = user_message.lower()
    
    # --- Anglais ---
    if locale == 'en':
        match = re.search(r'(?:what does|meaning of|define)\s+([^?]+)', msg)
        if match:
            term = match.group(1).strip()
            for w in WORDS:
                if w['mot'].lower() == term or term in w['sens'][0].lower():
                    return f"“{w['mot']}” ({w['phonetique']}) means: {w['sens'][0]}."
            return f"Sorry, I don't know the word “{term}”. Check the lexicon."
        match = re.search(r'how (?:do you say|to say)\s+([^?]+)\s+in dii\??', msg)
        if match:
            phrase_fr = match.group(1).strip()
            for p in PHRASES:
                if phrase_fr.lower() in p['francais'].lower():
                    return f"You can say: “{p['dii']}” (which means: {p['francais']})."
            for w in WORDS:
                if w['sens'][0].lower() == phrase_fr:
                    return f"The word “{phrase_fr}” is “{w['mot']}” ({w['phonetique']}) in Dii."
            return f"I don't know the translation of “{phrase_fr}” yet. Keep learning!"
        if any(g in msg for g in ['hello', 'hi', 'hey', 'good morning']):
            return "Hello! How can I help you learn Dii today?"
        if 'thank' in msg:
            return "You're welcome! Feel free to ask more questions."
        return "I'm an assistant for learning Dii. Ask me something like 'What does mí mean?' or 'How to say hello in Dii?'."
    
    # --- Allemand ---
    elif locale == 'de':
        match = re.search(r'(?:was bedeutet|definition von)\s+([^?]+)', msg)
        if match:
            term = match.group(1).strip()
            for w in WORDS:
                if w['mot'].lower() == term or term in w['sens'][0].lower():
                    return f"“{w['mot']}” ({w['phonetique']}) bedeutet: {w['sens'][0]}."
            return f"Entschuldigung, ich kenne das Wort “{term}” nicht. Schau im Lexikon nach."
        match = re.search(r'wie sagt man\s+([^?]+)\s+auf dii\??', msg)
        if match:
            phrase_fr = match.group(1).strip()
            for p in PHRASES:
                if phrase_fr.lower() in p['francais'].lower():
                    return f"Man sagt: “{p['dii']}” (bedeutet: {p['francais']})."
            for w in WORDS:
                if w['sens'][0].lower() == phrase_fr:
                    return f"Das Wort “{phrase_fr}” heißt auf Dii “{w['mot']}” ({w['phonetique']})."
            return f"Ich kenne die Übersetzung von “{phrase_fr}” noch nicht."
        if any(g in msg for g in ['hallo', 'guten morgen', 'hi']):
            return "Hallo! Wie kann ich dir helfen, Dii zu lernen?"
        if 'dank' in msg:
            return "Gern geschehen! Stelle ruhig weitere Fragen."
        return "Ich bin ein Assistent zum Erlernen von Dii. Stelle mir eine Frage wie 'Was bedeutet mí?' oder 'Wie sagt man Hallo auf Dii?'."
    
    # --- Français (par défaut) ---
    else:
        match = re.search(r'(?:que signifie|que veut dire|définition de|qu\'est-ce que)\s+([^?]+)', msg)
        if match:
            term = match.group(1).strip()
            for w in WORDS:
                if w['mot'].lower() == term or term in w['sens'][0].lower():
                    return f"“{w['mot']}” ({w['phonetique']}) signifie : {w['sens'][0]}."
            return f"Désolé, je ne connais pas le mot “{term}”. Consultez le lexique."
        match = re.search(r'comment dire\s+([^?]+)\s+en dii\??', msg)
        if match:
            phrase_fr = match.group(1).strip()
            for p in PHRASES:
                if phrase_fr.lower() in p['francais'].lower():
                    return f"On peut dire : “{p['dii']}” (qui signifie : {p['francais']})."
            for w in WORDS:
                if w['sens'][0].lower() == phrase_fr:
                    return f"Le mot “{phrase_fr}” se dit “{w['mot']}” ({w['phonetique']})."
            return f"Je ne connais pas encore la traduction de “{phrase_fr}”. Continuez à apprendre !"
        if any(g in msg for g in ['bonjour', 'salut', 'coucou', 'hello', 'hi']):
            return "Bonjour ! Comment puis-je vous aider à apprendre le Dii aujourd'hui ?"
        if 'merci' in msg:
            return "Avec plaisir ! N'hésitez pas si vous avez d'autres questions."
        return "Je suis un assistant pour apprendre le Dii. Posez-moi une question comme “Que signifie mí ?” ou “Comment dire bonjour en dii ?”."

@app.route('/api/chat/ai', methods=['POST'])
def chat_with_ollama():
    data = request.json
    user_message = data.get('message', '')
    locale = data.get('locale', 'fr')
    if not user_message:
        return jsonify({"reply": "Veuillez écrire un message."}), 400

    # 1. Recherche dans le dictionnaire complet
    dict_reply = search_dictionary(user_message)
    if dict_reply:
        return jsonify({"reply": dict_reply})

    # 2. Recherche dans le lexique de base (WORDS)
    for w in WORDS:
        if user_message.lower() in w['mot'].lower():
            if locale == 'en':
                return jsonify({"reply": f"“{w['mot']}” ({w['phonetique']}) means: {w['sens'][0]}."})
            elif locale == 'de':
                return jsonify({"reply": f"“{w['mot']}” ({w['phonetique']}) bedeutet: {w['sens'][0]}."})
            else:
                return jsonify({"reply": f"« {w['mot']} » ({w['phonetique']}) signifie : {w['sens'][0]}."})
        if user_message.lower() in w['sens'][0].lower():
            if locale == 'en':
                return jsonify({"reply": f"The word “{user_message}” is “{w['mot']}” in Dii."})
            elif locale == 'de':
                return jsonify({"reply": f"Das Wort “{user_message}” heißt auf Dii “{w['mot']}”."})
            else:
                return jsonify({"reply": f"Le mot « {user_message} » se dit « {w['mot']} » en dii."})

    # 3. Recherche dans les phrases
    for p in PHRASES:
        if user_message.lower() in p['francais'].lower():
            if locale == 'en':
                return jsonify({"reply": f"Phrase: “{p['dii']}”\nMeaning: {p['francais']}"})
            elif locale == 'de':
                return jsonify({"reply": f"Satz: “{p['dii']}”\nBedeutung: {p['francais']}"})
            else:
                return jsonify({"reply": f"Phrase : « {p['dii']} »\nSignification : {p['francais']}"})

    # 4. Appel à Ollama
    ollama_url = "http://localhost:11434/api/generate"
    model_name = "gemma3:1b"
    
    # Construction du prompt multilingue
    if locale == 'en':
        system_prompt = "You are an assistant for learning the Dii language. Answer in English. Be pedagogical, encouraging and concise (max 150 words)."
    elif locale == 'de':
        system_prompt = "Du bist ein Assistent zum Erlernen der Dii-Sprache. Antworte auf Deutsch. Sei pädagogisch, ermutigend und prägnant (max. 150 Wörter)."
    else:
        system_prompt = "Tu es un assistant pour apprendre la langue dii. Réponds en français. Sois pédagogique, encourageant et concis (max 150 mots)."

    context = get_dictionary_context(user_message)
    prompt = f"""{system_prompt}
Voici quelques informations du dictionnaire :
{context}
Question de l'utilisateur : {user_message}
Assistant :"""

    try:
        response = requests.post(ollama_url, json={
            "model": model_name,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0.7, "max_tokens": 300}
        }, timeout=30)
        if response.status_code == 200:
            reply = response.json().get('response', '').strip()
            if reply:
                return jsonify({"reply": reply})
            else:
                if locale == 'en':
                    return jsonify({"reply": "I couldn't generate a response."})
                elif locale == 'de':
                    return jsonify({"reply": "Ich konnte keine Antwort generieren."})
                else:
                    return jsonify({"reply": "Je n'ai pas pu générer de réponse."})
        else:
            print(f"Erreur Ollama: {response.status_code}")
            return jsonify({"reply": get_fallback_response(user_message, locale)})
    except Exception as e:
        print(f"Erreur Ollama: {e}")
        return jsonify({"reply": get_fallback_response(user_message, locale)})

# ------------------------------------------------------------------
# 13. Routes d'authentification (inchangées)
# ------------------------------------------------------------------
@app.route('/api/register', methods=['POST'])
def register():
    username = request.form.get('username')
    password = request.form.get('password')
    email = request.form.get('email', '')
    if not username or not password:
        return jsonify({"error": "Nom d'utilisateur et mot de passe requis"}), 400
    file = request.files.get('profile_picture')
    filename = 'default_avatar.png'
    if file and allowed_file(file.filename):
        ext = file.filename.rsplit('.', 1)[1].lower()
        safe_username = secure_filename(username)
        unique_id = secrets.token_hex(4)
        filename = f"{safe_username}_{unique_id}.{ext}"
        file.save(os.path.join(app.config['UPLOAD_FOLDER'], filename))
    conn = sqlite3.connect('users.db')
    c = conn.cursor()
    try:
        c.execute("INSERT INTO users (username, password, email, profile_picture) VALUES (?, ?, ?, ?)",
                  (username, hash_password(password), email, filename))
        conn.commit()
        user_id = c.lastrowid
        token = create_token(user_id)
        conn.close()
        return jsonify({
            "token": token,
            "user_id": user_id,
            "username": username,
            "profile_picture": filename
        })
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": "Nom d'utilisateur déjà pris"}), 400

@app.route('/api/login', methods=['POST'])
def login():
    cleanup_expired_tokens()
    data = request.json
    username = data.get('username')
    password = data.get('password')
    if not username or not password:
        return jsonify({"error": "Nom d'utilisateur et mot de passe requis"}), 400
    conn = sqlite3.connect('users.db')
    c = conn.cursor()
    c.execute("SELECT id, username, profile_picture FROM users WHERE username=? AND password=?",
              (username, hash_password(password)))
    user = c.fetchone()
    conn.close()
    if user:
        token = create_token(user[0])
        return jsonify({
            "token": token,
            "user_id": user[0],
            "username": user[1],
            "profile_picture": user[2]
        })
    else:
        return jsonify({"error": "Nom d'utilisateur ou mot de passe incorrect"}), 401

@app.route('/api/user/progress', methods=['GET'])
@login_required
def get_progress():
    conn = sqlite3.connect('users.db')
    c = conn.cursor()
    c.execute("SELECT data_key, data_value FROM user_progress WHERE user_id=?", (request.user_id,))
    rows = c.fetchall()
    conn.close()
    progress = {row[0]: row[1] for row in rows}
    return jsonify(progress)

@app.route('/api/user/progress', methods=['POST'])
@login_required
def save_progress():
    data = request.json
    conn = sqlite3.connect('users.db')
    c = conn.cursor()
    for key, value in data.items():
        if isinstance(value, (dict, list)):
            value = json.dumps(value)
        c.execute("INSERT OR REPLACE INTO user_progress (user_id, data_key, data_value, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                  (request.user_id, key, value))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})

@app.route('/uploads/<filename>')
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)

# ------------------------------------------------------------------
# 14. WebSockets (temps réel)
# ------------------------------------------------------------------
@socketio.on('connect')
def handle_connect():
    live_connections.append(request.sid)
    print(f"Client connecté: {request.sid}")
    emit('connected', {
        'message': 'Bienvenue dans DiiLearn!',
        'users_online': len(live_connections),
        'total_words': len(WORDS)
    })

@socketio.on('disconnect')
def handle_disconnect():
    if request.sid in live_connections:
        live_connections.remove(request.sid)
    print(f"Client déconnecté: {request.sid}")
    emit('user_count', {'count': len(live_connections)}, broadcast=True)

@socketio.on('ton_analysis')
def handle_ton_analysis(data):
    word = data.get('word', '')
    user_ton = data.get('ton_pattern', [])
    target_word = next((w for w in WORDS if w['mot'] == word), None)
    if target_word:
        score = random.randint(60, 100)
        emit('ton_result', {
            'word': word,
            'score': score,
            'target_ton': target_word['ton'],
            'user_ton': user_ton,
            'feedback': get_feedback(score),
            'animation': 'fireworks' if score > 85 else 'confetti'
        })
    else:
        emit('ton_result', {'error': 'Mot non trouvé', 'score': 0})

@socketio.on('chat_message')
def handle_chat_message(data):
    emit('new_message', {
        'user': data.get('user', 'Anonyme'),
        'message': data.get('message', ''),
        'timestamp': datetime.now().isoformat()
    }, broadcast=True)

def get_feedback(score):
    if score >= 90:
        return "Excellent ! Ton parfait ! 🎉"
    elif score >= 75:
        return "Très bien ! Continue comme ça ! 👍"
    elif score >= 60:
        return "Pas mal ! Encore un peu de pratique. 💪"
    else:
        return "Essaie encore, tu y arriveras ! ✨"

# ------------------------------------------------------------------
# 15. Lancement
# ------------------------------------------------------------------
if __name__ == '__main__':
    print("""
    ╔══════════════════════════════════════╗
    ║    🚀 DiiLearn API WOW démarrée!    ║
    ║    ➡️  http://localhost:5000        ║
    ║    ➡️  WS: ws://localhost:5000      ║
    ╚══════════════════════════════════════╝
    """)
    socketio.run(app, host='0.0.0.0', port=5000, debug=True)
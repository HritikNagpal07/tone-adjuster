
import os
from flask import Flask, request, jsonify, render_template, redirect, url_for, flash
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import create_engine
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from openai import OpenAI
from dotenv import load_dotenv
import stripe
from datetime import datetime, date

load_dotenv()

app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'dev-secret-key-change-me')
app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('DATABASE_URL', 'sqlite:///users.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Initialize SQLAlchemy without attaching to the app yet so we can
# fallback to a local SQLite DB if the configured DATABASE_URL is
# unreachable in this environment.
db = SQLAlchemy()
login_manager = LoginManager(app)
login_manager.login_view = 'login'

# API keys
openai_client = OpenAI(api_key=os.getenv('OPENAI_API_KEY'))
stripe.api_key = os.getenv('STRIPE_SECRET_KEY')

# User model
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(200))
    is_premium = db.Column(db.Boolean, default=False)
    adjustments_today = db.Column(db.Integer, default=0)
    last_adjustment_date = db.Column(db.Date, default=date.today)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def can_adjust(self):
        if self.last_adjustment_date != date.today():
            self.adjustments_today = 0
            self.last_adjustment_date = date.today()
            db.session.commit()
        if self.is_premium:
            return True
        return self.adjustments_today < 5

    def increment_adjustments(self):
        self.adjustments_today += 1
        db.session.commit()

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# Create tables
with app.app_context():
    # Test the configured DATABASE_URL first; if it's unreachable, fall
    # back to a local SQLite database for local development.
    db_uri = app.config.get('SQLALCHEMY_DATABASE_URI')
    try:
        test_engine = create_engine(db_uri)
        conn = test_engine.connect()
        conn.close()
        db.init_app(app)
        db.create_all()
    except Exception as e:
        print('Warning: could not connect to DATABASE_URL, falling back to sqlite:///users.db')
        print(e)
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///users.db'
        db.init_app(app)
        db.create_all()

# Tones list
TONES = ['professional', 'friendly', 'persuasive', 'sarcastic', 'enthusiastic', 'formal', 'casual']

# Routes
@app.route('/')
def index():
    return render_template('index.html', tones=TONES)

@app.route('/adjust', methods=['POST'])
@login_required
def adjust():
    data = request.get_json()
    text = data.get('text', '')
    tone = data.get('tone', 'professional')
    if not text:
        return jsonify({'error': 'No text provided'}), 400
    if not current_user.can_adjust():
        return jsonify({'error': 'Daily limit reached. Upgrade to premium.'}), 403

    prompt = f"Rewrite the following text in a {tone} tone:\n\n{text}"
    try:
        response = openai_client.chat.completions.create(
            model="gpt-3.5-turbo",
            messages=[
                {"role": "system", "content": "You rewrite text in different tones."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.7,
            max_tokens=500
        )
        # match previous behavior: the assistant content is at
        # response.choices[0].message.content
        rewritten = response.choices[0].message.content.strip()
        current_user.increment_adjustments()
        return jsonify({'rewritten': rewritten})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form['username']
        email = request.form['email']
        password = request.form['password']
        if User.query.filter_by(username=username).first():
            flash('Username already exists')
            return redirect(url_for('register'))
        user = User(username=username, email=email)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        login_user(user)
        return redirect(url_for('index'))
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        user = User.query.filter_by(username=username).first()
        if user and user.check_password(password):
            login_user(user)
            return redirect(url_for('index'))
        flash('Invalid username or password')
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('index'))

@app.route('/upgrade')
@login_required
def upgrade():
    return render_template('upgrade.html', stripe_publishable_key=os.getenv('STRIPE_PUBLISHABLE_KEY'))

@app.route('/create-checkout-session', methods=['POST'])
@login_required
def create_checkout_session():
    try:
        checkout_session = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{
                'price_data': {
                    'currency': 'usd',
                    'product_data': {'name': 'Premium Upgrade'},
                    'unit_amount': 999,
                },
                'quantity': 1,
            }],
            mode='payment',
            success_url=url_for('payment_success', _external=True) + '?session_id={CHECKOUT_SESSION_ID}',
            cancel_url=url_for('payment_cancel', _external=True),
            metadata={'user_id': current_user.id}
        )
        return jsonify({'id': checkout_session.id})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/payment-success')
@login_required
def payment_success():
    session_id = request.args.get('session_id')
    if session_id:
        session = stripe.checkout.Session.retrieve(session_id)
        if session.payment_status == 'paid':
            current_user.is_premium = True
            db.session.commit()
            flash('You are now a premium user!')
            return redirect(url_for('index'))

@app.route('/payment-cancel')
@login_required
def payment_cancel():
    flash('Payment cancelled.')
    return redirect(url_for('index'))

if __name__ == '__main__':
    app.run(debug=True)

"""Shared by the settings routes: the blueprint, email sending, cloud/storage helpers."""

from flask import Blueprint, request
import os
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from models.db import db
from services.jwt_service import verify_token
import services.mail_transport as mail_transport


settings_bp = Blueprint("settings", __name__)

# ==========================================
# Email configuration (from environment, never hard-code credentials)
#   export MAIL_USERNAME="you@gmail.com"
#   export MAIL_PASSWORD="<new gmail app password>"
# ==========================================
MAIL_SERVER = os.environ.get("MAIL_SERVER", "smtp.gmail.com")

MAIL_PORT = int(os.environ.get("MAIL_PORT", 587))


MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "")

MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "")

MAIL_DEFAULT_SENDER = os.environ.get("MAIL_DEFAULT_SENDER", MAIL_USERNAME)

if not MAIL_USERNAME or not MAIL_PASSWORD:
    print("⚠️  MAIL_USERNAME / MAIL_PASSWORD not set: verification emails will fail")

def get_user_id_from_request():
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None
    token = auth_header.split(' ')[1]
    user_data = verify_token(token)
    if not user_data:
        return None
    return user_data.get('id')

def fresh_connection():
    """
    Get a connection that is guaranteed to see the latest committed data.

    Pooled InnoDB connections run in REPEATABLE READ. If an earlier SELECT on
    the same connection never ended its transaction, later SELECTs keep
    reading the old snapshot, which is how a changed email can look unchanged.
    Committing right away ends any stale snapshot.
    """
    conn = db.get_connection()
    try:
        conn.commit()
    except Exception:
        pass
    return conn

def send_email(to_email, subject, html_content, text_content=None):
    """Send email using SMTP (or Brevo over HTTPS when BREVO_API_KEY is set)"""
    try:
        if mail_transport.api_enabled():
            mail_transport.send(to_email, subject, text_content, html_content)
            print(f"✅ Email sent to {to_email}")
            return True
        msg = MIMEMultipart('alternative')
        msg['Subject'] = subject
        msg['From'] = MAIL_DEFAULT_SENDER
        msg['To'] = to_email

        if text_content:
            part1 = MIMEText(text_content, 'plain')
            msg.attach(part1)

        part2 = MIMEText(html_content, 'html')
        msg.attach(part2)

        with smtplib.SMTP(MAIL_SERVER, MAIL_PORT) as server:
            server.starttls()
            server.login(MAIL_USERNAME, MAIL_PASSWORD)
            server.sendmail(MAIL_DEFAULT_SENDER, to_email, msg.as_string())

        print(f"✅ Email sent to {to_email}")
        return True
    except Exception as e:
        print(f"❌ Failed to send email: {e}")
        return False

def ensure_settings_columns():
    """Ensure all needed columns/tables exist"""
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            try:
                cursor.execute("ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS show_online_status BOOLEAN DEFAULT TRUE")
            except Exception as e:
                print(f"Note: show_online_status column - {e}")

            try:
                cursor.execute("ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS message_privacy ENUM('everyone', 'friends') DEFAULT 'everyone'")
            except Exception as e:
                print(f"Note: message_privacy column - {e}")

            try:
                cursor.execute("ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS notify_tags TINYINT(1) NOT NULL DEFAULT 1")
            except Exception as e:
                print(f"Note: notify_tags column - {e}")

            try:
                cursor.execute("ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS notify_mentions TINYINT(1) NOT NULL DEFAULT 1")
            except Exception as e:
                print(f"Note: notify_mentions column - {e}")

            try:
                cursor.execute("ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS notify_new_story TINYINT(1) NOT NULL DEFAULT 1")
            except Exception as e:
                print(f"Note: notify_new_story column - {e}")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS deleted_account_feedback (
                    id INT PRIMARY KEY AUTO_INCREMENT,
                    user_id INT NOT NULL,
                    category VARCHAR(255) NOT NULL,
                    description TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_user_id (user_id)
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS delete_account_requests (
                    user_id INT PRIMARY KEY,
                    code VARCHAR(12) NOT NULL,
                    attempts INT NOT NULL DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            conn.commit()
    except Exception as e:
        print(f"Error ensuring settings columns: {e}")
    finally:
        db.return_connection(conn)

# Ensure settings columns exist on import
try:
    ensure_settings_columns()
except Exception as e:
    print(f"Initial setup note: {e}")

print("✅ settings_routes.py loaded")

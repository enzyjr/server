from flask_mail import Message
from config import MAIL_DEFAULT_SENDER, MAIL_USERNAME
import services.mail_transport as mail_transport

mail = None


def init_mail(app_mail):
    global mail
    mail = app_mail


def send_email(to, subject, plain_text, html_body=None):
    """Generic email sender"""
    if mail_transport.api_enabled():      # Render: HTTPS email (SMTP is blocked there)
        mail_transport.send(to, subject, plain_text, html_body)
        print(f"📧 Email sent to {to}")
        return
    if mail is None:
        raise RuntimeError(
            "Mail service not initialized — call init_mail(app.mail) in app.py"
        )

    msg = Message(
        subject=subject,
        sender=MAIL_DEFAULT_SENDER or MAIL_USERNAME,
        recipients=[to]
    )
    msg.body = plain_text
    if html_body:
        msg.html = html_body

    mail.send(msg)
    print(f"📧 Email sent to {to}")


def send_verification_email(email, code):
    """Send user verification code"""
    subject = "Your Verification Code - Pins"
    plain_text = f"""
Your verification code is:

{code}

Expires in 10 minutes.
"""
    html_body = f"""
    <html>
    <head>
        <style>
            body {{ font-family: Arial, sans-serif; background: #0a0a0a; color: #fff; padding: 40px 20px; }}
            .container {{ max-width: 500px; margin: 0 auto; background: #1a1a2e; border-radius: 16px; padding: 40px; border: 1px solid rgba(255,255,255,0.05); }}
            .code {{ font-size: 48px; font-weight: 800; color: #6c4cff; letter-spacing: 8px; text-align: center; padding: 20px; background: rgba(108,76,255,0.08); border-radius: 12px; margin: 20px 0; }}
            .text {{ color: rgba(255,255,255,0.7); text-align: center; font-size: 16px; line-height: 1.6; }}
            .footer {{ text-align: center; color: rgba(255,255,255,0.2); font-size: 12px; margin-top: 30px; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div style="text-align: center; margin-bottom: 20px;">
                <span style="font-size: 28px; font-weight: 800; color: #fff;">Pins</span>
            </div>
            <div class="text">Your verification code is:</div>
            <div class="code">{code}</div>
            <div class="text" style="font-size: 14px; color: rgba(255,255,255,0.4);">
                This code will expire in <strong>10 minutes</strong>.
            </div>
            <div class="footer">This is an automated message. Do not reply.</div>
        </div>
    </body>
    </html>
    """

    send_email(email, subject, plain_text, html_body)


def send_reset_password_email(email, code):
    """Send password reset code"""
    subject = "Reset Your Password - Pins"
    plain_text = f"""
You requested to reset your password.

Your reset code is:

{code}

Expires in 10 minutes.

If you didn't request this, please ignore this email.
"""
    html_body = f"""
    <html>
    <head>
        <style>
            body {{ font-family: Arial, sans-serif; background: #0a0a0a; color: #fff; padding: 40px 20px; }}
            .container {{ max-width: 500px; margin: 0 auto; background: #1a1a2e; border-radius: 16px; padding: 40px; border: 1px solid rgba(255,255,255,0.05); }}
            .code {{ font-size: 48px; font-weight: 800; color: #6c4cff; letter-spacing: 8px; text-align: center; padding: 20px; background: rgba(108,76,255,0.08); border-radius: 12px; margin: 20px 0; }}
            .text {{ color: rgba(255,255,255,0.7); text-align: center; font-size: 16px; line-height: 1.6; }}
            .footer {{ text-align: center; color: rgba(255,255,255,0.2); font-size: 12px; margin-top: 30px; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div style="text-align: center; margin-bottom: 20px;">
                <span style="font-size: 28px; font-weight: 800; color: #fff;">Pins</span>
            </div>
            <div class="text">You requested to reset your password.</div>
            <div class="code">{code}</div>
            <div class="text" style="font-size: 14px; color: rgba(255,255,255,0.4);">
                This code will expire in <strong>10 minutes</strong>.
            </div>
            <div class="footer">If you didn't request this, please ignore this email.</div>
        </div>
    </body>
    </html>
    """

    send_email(email, subject, plain_text, html_body)


def send_admin_verification_email(email, code):
    """Send admin verification code for login"""
    subject = "🔐 Admin Login Code - Pins"
    plain_text = f"""
Pins Admin Login

Enter this code to access the administration center:

{code}

This code will expire in 10 minutes.

---
This is an automated message. Do not reply.
"""
    html_body = f"""
    <html>
    <head>
        <style>
            body {{ font-family: Arial, sans-serif; background: #0a0a0a; color: #fff; padding: 40px 20px; }}
            .container {{ max-width: 500px; margin: 0 auto; background: #1a1a2e; border-radius: 16px; padding: 40px; border: 1px solid rgba(255,255,255,0.05); }}
            .code {{ font-size: 48px; font-weight: 800; color: #6c4cff; letter-spacing: 8px; text-align: center; padding: 20px; background: rgba(108,76,255,0.08); border-radius: 12px; margin: 20px 0; }}
            .text {{ color: rgba(255,255,255,0.7); text-align: center; font-size: 16px; line-height: 1.6; }}
            .footer {{ text-align: center; color: rgba(255,255,255,0.2); font-size: 12px; margin-top: 30px; }}
            .label {{ color: rgba(255,255,255,0.4); font-size: 14px; text-align: center; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div style="text-align: center; margin-bottom: 20px;">
                <span style="font-size: 28px; font-weight: 800; color: #fff;">Pins</span>
                <span style="color: rgba(255,255,255,0.2); font-size: 14px;"> • Admin</span>
            </div>
            <div class="text">Enter the code below to access the administration center:</div>
            <div class="code">{code}</div>
            <div class="text" style="font-size: 14px; color: rgba(255,255,255,0.4);">
                This code will expire in <strong>10 minutes</strong>.
            </div>
            <div class="footer">This is an automated message. Do not reply.</div>
        </div>
    </body>
    </html>
    """

    send_email(email, subject, plain_text, html_body)


def send_two_factor_email(to_email, code):
    """Send 2FA login code"""
    subject = "Your Pinswipe security code"

    plain_text = f"""
Your Pinswipe security code is:

{code}

This code expires in 10 minutes.

If you didn't try to sign in, you can safely ignore this email.
"""

    html_body = f"""
    <html>
    <head>
        <style>
            body {{ font-family: Arial, sans-serif; background: #0a0a0a; color: #fff; padding: 40px 20px; }}
            .container {{ max-width: 500px; margin: 0 auto; background: #1a1a2e; border-radius: 16px; padding: 40px; border: 1px solid rgba(255,255,255,0.05); }}
            .code {{ font-size: 48px; font-weight: 800; color: #6c4cff; letter-spacing: 8px; text-align: center; padding: 20px; background: rgba(108,76,255,0.08); border-radius: 12px; margin: 20px 0; }}
            .text {{ color: rgba(255,255,255,0.7); text-align: center; font-size: 16px; line-height: 1.6; }}
            .footer {{ text-align: center; color: rgba(255,255,255,0.2); font-size: 12px; margin-top: 30px; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div style="text-align: center; margin-bottom: 20px;">
                <span style="font-size: 28px; font-weight: 800; color: #fff;">Pinswipe</span>
            </div>
            <div class="text">Your one-time security code is:</div>
            <div class="code">{code}</div>
            <div class="text" style="font-size: 14px; color: rgba(255,255,255,0.4);">
                This code will expire in <strong>10 minutes</strong>.
            </div>
            <div class="footer">
                If you didn't try to sign in, you can safely ignore this email.
            </div>
        </div>
    </body>
    </html>
    """

    send_email(to_email, subject, plain_text, html_body)


def send_advertiser_verification_email(email, code):
    """Send advertiser verification code after signup"""
    subject = "Verify Your Advertiser Email - Pinswipe"
    plain_text = f"""
Welcome to Pinswipe Ads!

Your advertiser account verification code is:

{code}

This code expires in 1 hour.

If you didn't create this account, please ignore this email.
"""
    html_body = f"""
    <html>
    <head>
        <style>
            body {{ font-family: Arial, sans-serif; background: #0a0a0a; color: #fff; padding: 40px 20px; }}
            .container {{ max-width: 500px; margin: 0 auto; background: #1a1a2e; border-radius: 16px; padding: 40px; border: 1px solid rgba(255,255,255,0.05); }}
            .code {{ font-size: 48px; font-weight: 800; color: #6c4cff; letter-spacing: 8px; text-align: center; padding: 20px; background: rgba(108,76,255,0.08); border-radius: 12px; margin: 20px 0; }}
            .text {{ color: rgba(255,255,255,0.7); text-align: center; font-size: 16px; line-height: 1.6; }}
            .footer {{ text-align: center; color: rgba(255,255,255,0.2); font-size: 12px; margin-top: 30px; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div style="text-align: center; margin-bottom: 20px;">
                <span style="font-size: 28px; font-weight: 800; color: #fff;">Pinswipe</span>
                <span style="color: rgba(255,255,255,0.2); font-size: 14px;"> • Advertiser</span>
            </div>
            <div class="text">Welcome! Please verify your email using the code below:</div>
            <div class="code">{code}</div>
            <div class="text" style="font-size: 14px; color: rgba(255,255,255,0.4);">
                This code will expire in <strong>1 hour</strong>.
            </div>
            <div class="footer">If you didn't create this account, please ignore this email.</div>
        </div>
    </body>
    </html>
    """

    send_email(email, subject, plain_text, html_body)


def send_advertiser_two_factor_email(email, code):
    """Send advertiser 2FA login code"""
    subject = "Advertiser Security Code - Pinswipe"
    plain_text = f"""
Your Pinswipe advertiser security code is:

{code}

This code expires in 10 minutes.

If you didn't try to sign in, you can safely ignore this email.
"""
    html_body = f"""
    <html>
    <head>
        <style>
            body {{ font-family: Arial, sans-serif; background: #0a0a0a; color: #fff; padding: 40px 20px; }}
            .container {{ max-width: 500px; margin: 0 auto; background: #1a1a2e; border-radius: 16px; padding: 40px; border: 1px solid rgba(255,255,255,0.05); }}
            .code {{ font-size: 48px; font-weight: 800; color: #6c4cff; letter-spacing: 8px; text-align: center; padding: 20px; background: rgba(108,76,255,0.08); border-radius: 12px; margin: 20px 0; }}
            .text {{ color: rgba(255,255,255,0.7); text-align: center; font-size: 16px; line-height: 1.6; }}
            .footer {{ text-align: center; color: rgba(255,255,255,0.2); font-size: 12px; margin-top: 30px; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div style="text-align: center; margin-bottom: 20px;">
                <span style="font-size: 28px; font-weight: 800; color: #fff;">Pinswipe</span>
                <span style="color: rgba(255,255,255,0.2); font-size: 14px;"> • Advertiser</span>
            </div>
            <div class="text">Your one-time security code is:</div>
            <div class="code">{code}</div>
            <div class="text" style="font-size: 14px; color: rgba(255,255,255,0.4);">
                This code will expire in <strong>10 minutes</strong>.
            </div>
            <div class="footer">
                If you didn't try to sign in, you can safely ignore this email.
            </div>
        </div>
    </body>
    </html>
    """

    send_email(email, subject, plain_text, html_body)


def send_advertiser_reset_password_email(email, code):
    """Send advertiser password reset code"""
    subject = "Reset Your Advertiser Password - Pinswipe"
    plain_text = f"""
You requested to reset your Pinswipe advertiser password.

Your reset code is:

{code}

This code expires in 10 minutes.

If you didn't request this, please ignore this email.
"""
    html_body = f"""
    <html>
    <head>
        <style>
            body {{ font-family: Arial, sans-serif; background: #0a0a0a; color: #fff; padding: 40px 20px; }}
            .container {{ max-width: 500px; margin: 0 auto; background: #1a1a2e; border-radius: 16px; padding: 40px; border: 1px solid rgba(255,255,255,0.05); }}
            .code {{ font-size: 48px; font-weight: 800; color: #6c4cff; letter-spacing: 8px; text-align: center; padding: 20px; background: rgba(108,76,255,0.08); border-radius: 12px; margin: 20px 0; }}
            .text {{ color: rgba(255,255,255,0.7); text-align: center; font-size: 16px; line-height: 1.6; }}
            .footer {{ text-align: center; color: rgba(255,255,255,0.2); font-size: 12px; margin-top: 30px; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div style="text-align: center; margin-bottom: 20px;">
                <span style="font-size: 28px; font-weight: 800; color: #fff;">Pinswipe</span>
                <span style="color: rgba(255,255,255,0.2); font-size: 14px;"> • Advertiser</span>
            </div>
            <div class="text">You requested to reset your password.</div>
            <div class="code">{code}</div>
            <div class="text" style="font-size: 14px; color: rgba(255,255,255,0.4);">
                This code will expire in <strong>10 minutes</strong>.
            </div>
            <div class="footer">If you didn't request this, please ignore this email.</div>
        </div>
    </body>
    </html>
    """

    send_email(email, subject, plain_text, html_body) 
import jwt
from datetime import datetime, timedelta
from config import JWT_SECRET_KEY


def generate_token(user, role=None):
    """Generate JWT token for user (expires in 24 hours for admin).

    role: "user" (default), "admin" (automatic when is_admin) or "advertiser".
    The role is signed into the token so an app-user token can never act as an advertiser
    with the same number, and an advertiser token can never act as an app user.
    """
    # Check if admin user - set 24 hours expiration
    if user.get('is_admin'):
        expires_delta = timedelta(hours=24)  # 24 hours for admin
    else:
        expires_delta = timedelta(seconds=86400 * 30)  # 30 days for regular users
    
    exp = datetime.utcnow() + expires_delta
    
    if user.get('is_admin'):
        role = "admin"
    role = role or "user"
    payload = {
        "role": role,
        "user_id": user["id"],
        "email": user.get("email", ""),
        "fullname": user.get("fullname", ""),
        "username": user.get("username", ""),
        "country": user.get("country", ""),
        "is_verified": user.get("is_verified", False),
        "is_admin": user.get("is_admin", False),
        "exp": exp,
        "iat": datetime.utcnow()
    }
    
    token = jwt.encode(payload, JWT_SECRET_KEY, algorithm="HS256")
    
    if isinstance(token, bytes):
        token = token.decode('utf-8')
    
    return token


def decode_token(token):
    """Decode and verify JWT token"""
    try:
        decoded = jwt.decode(token, JWT_SECRET_KEY, algorithms=["HS256"])
        return decoded
    except jwt.ExpiredSignatureError:
        print("Token expired")
        return None
    except jwt.InvalidTokenError as e:
        print("Invalid token error:", str(e))
        return None


def verify_token(token, role=None):
    """Verify token and return user data if valid.

    role=None         -> app-user and admin tokens only (an advertiser token is refused)
    role="advertiser" -> advertiser tokens only
    Tokens made before roles existed carry no role: they count as app-user tokens
    (admin tokens are recognised by is_admin), so signed-in users stay signed in.
    """
    decoded = decode_token(token)
    
    if not decoded:
        return None
    
    user_id = decoded.get("user_id")
    if not user_id:
        print("No user_id in token")
        return None

    token_role = decoded.get("role") or ("admin" if decoded.get("is_admin") else "user")
    if role == "advertiser":
        if token_role != "advertiser":
            return None
    elif token_role == "advertiser":
        return None
    
    return {
        "role": token_role,
        "id": user_id,
        "email": decoded.get("email", ""),
        "fullname": decoded.get("fullname", ""),
        "username": decoded.get("username", ""),
        "country": decoded.get("country", ""),
        "is_verified": decoded.get("is_verified", False),
        "is_admin": decoded.get("is_admin", False)
    }


def get_user_id_from_token(token):
    """Extract user ID from token"""
    user_data = verify_token(token)
    if user_data:
        return user_data.get('id')
    return None


def get_user_from_token(token):
    """Extract full user data from token"""
    return verify_token(token)


def get_token_expiration(token):
    """Get token expiration time"""
    try:
        decoded = jwt.decode(token, JWT_SECRET_KEY, algorithms=["HS256"])
        exp_timestamp = decoded.get('exp')
        if exp_timestamp:
            return datetime.fromtimestamp(exp_timestamp)
        return None
    except Exception:
        return None


def is_token_expired(token):
    """Check if token is expired"""
    exp = get_token_expiration(token)
    if exp:
        return exp < datetime.utcnow()
    return True


def refresh_token(token):
    """Refresh token if not expired (extend by 24 hours for admin)"""
    decoded = decode_token(token)
    if not decoded:
        return None
    
    user_data = {
        "id": decoded.get("user_id"),
        "email": decoded.get("email", ""),
        "fullname": decoded.get("fullname", ""),
        "username": decoded.get("username", ""),
        "country": decoded.get("country", ""),
        "is_verified": decoded.get("is_verified", False),
        "is_admin": decoded.get("is_admin", False)
    }
    
    return generate_token(user_data, role=decoded.get("role"))
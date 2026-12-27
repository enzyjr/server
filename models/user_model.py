from models.db import db

class UserModel:
    
    @staticmethod
    def get_connection():
        return db.get_connection()
    
    @staticmethod
    def create(fullname, username, email, password_hash, country=None):
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO users(
                    fullname,
                    username,
                    email,
                    password,
                    is_verified,
                    country
                )
                VALUES(%s, %s, %s, %s, %s, %s)
                """,
                (fullname, username, email, password_hash, False, country)
            )
            conn.commit()
            return cursor.lastrowid
    
    @staticmethod
    def find_by_email_or_username(identifier):
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT *
                FROM users
                WHERE email = %s OR username = %s
                """,
                (identifier, identifier)
            )
            return cursor.fetchone()
    
    @staticmethod
    def find_by_id(user_id):
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT 
                    id,
                    fullname,
                    username,
                    email,
                    bio,
                    country,
                    profile_picture,
                    is_verified,
                    created_at
                FROM users
                WHERE id = %s
                """,
                (user_id,)
            )
            return cursor.fetchone()
    
    @staticmethod
    def find_by_email(email):
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM users WHERE email = %s",
                (email,)
            )
            return cursor.fetchone()
    
    @staticmethod
    def find_by_username(username):
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM users WHERE username = %s",
                (username,)
            )
            return cursor.fetchone()
    
    @staticmethod
    def verify_user(user_id):
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE users SET is_verified = 1 WHERE id = %s",
                (user_id,)
            )
            conn.commit()
    
    @staticmethod
    def update_profile(user_id, data):
        conn = db.get_connection()
        with conn.cursor() as cursor:
            update_fields = []
            params = []
            
            if 'fullname' in data and data['fullname'] is not None:
                update_fields.append("fullname = %s")
                params.append(data['fullname'])
            
            if 'username' in data and data['username'] is not None:
                update_fields.append("username = %s")
                params.append(data['username'])
            
            if 'bio' in data and data['bio'] is not None:
                update_fields.append("bio = %s")
                params.append(data['bio'])
            
            if 'country' in data and data['country'] is not None:
                update_fields.append("country = %s")
                params.append(data['country'])
            
            if 'profile_picture' in data and data['profile_picture'] is not None:
                update_fields.append("profile_picture = %s")
                params.append(data['profile_picture'])
            
            if not update_fields:
                conn.close()
                return False
            
            params.append(user_id)
            
            query = f"""
                UPDATE users
                SET {', '.join(update_fields)}
                WHERE id = %s
            """
            
            cursor.execute(query, params)
            conn.commit()
        conn.close()
        return True
    
    @staticmethod
    def check_username_exists(username, exclude_user_id=None):
        conn = db.get_connection()
        with conn.cursor() as cursor:
            if exclude_user_id:
                cursor.execute(
                    """
                    SELECT id FROM users 
                    WHERE username = %s AND id != %s
                    """,
                    (username, exclude_user_id)
                )
            else:
                cursor.execute(
                    "SELECT id FROM users WHERE username = %s",
                    (username,)
                )
            result = cursor.fetchone() is not None
        conn.close()
        return result
    
    @staticmethod
    def check_email_exists(email, exclude_user_id=None):
        conn = db.get_connection()
        with conn.cursor() as cursor:
            if exclude_user_id:
                cursor.execute(
                    """
                    SELECT id FROM users 
                    WHERE email = %s AND id != %s
                    """,
                    (email, exclude_user_id)
                )
            else:
                cursor.execute(
                    "SELECT id FROM users WHERE email = %s",
                    (email,)
                )
            result = cursor.fetchone() is not None
        conn.close()
        return result
    
    @staticmethod
    def update_profile_picture(user_id, picture_path):
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE users
                SET profile_picture = %s
                WHERE id = %s
                """,
                (picture_path, user_id)
            )
            conn.commit()
        conn.close()
        return True
    
    @staticmethod
    def get_all_users_except(user_id):
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT 
                    id,
                    fullname,
                    username,
                    email,
                    bio,
                    country,
                    profile_picture,
                    is_verified,
                    created_at
                FROM users
                WHERE id != %s
                ORDER BY username ASC
                """,
                (user_id,)
            )
            result = cursor.fetchall()
        conn.close()
        return result
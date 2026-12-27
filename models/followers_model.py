from models.db import db
import random

class FollowersModel:
    
    @staticmethod
    def create_follow(follower_id, following_id):
        conn = db.get_new_connection()
        if not conn:
            conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO followers (follower_id, following_id)
                VALUES (%s, %s)
                """,
                (follower_id, following_id)
            )
            conn.commit()
            last_id = cursor.lastrowid
        conn.close()
        return last_id
    
    @staticmethod
    def delete_follow(follower_id, following_id):
        conn = db.get_new_connection()
        if not conn:
            conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                DELETE FROM followers
                WHERE follower_id = %s AND following_id = %s
                """,
                (follower_id, following_id)
            )
            conn.commit()
            result = cursor.rowcount > 0
        conn.close()
        return result
    
    @staticmethod
    def check_following(follower_id, following_id):
        conn = db.get_new_connection()
        if not conn:
            conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id FROM followers
                WHERE follower_id = %s AND following_id = %s
                """,
                (follower_id, following_id)
            )
            result = cursor.fetchone() is not None
        conn.close()
        return result
    
    @staticmethod
    def get_followers(user_id):
        conn = db.get_new_connection()
        if not conn:
            conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT u.id, u.fullname, u.username, u.profile_picture
                FROM followers f
                JOIN users u ON f.follower_id = u.id
                WHERE f.following_id = %s
                ORDER BY f.created_at DESC
                """,
                (user_id,)
            )
            result = cursor.fetchall()
        conn.close()
        return result
    
    @staticmethod
    def get_following(user_id):
        conn = db.get_new_connection()
        if not conn:
            conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT u.id, u.fullname, u.username, u.profile_picture
                FROM followers f
                JOIN users u ON f.following_id = u.id
                WHERE f.follower_id = %s
                ORDER BY f.created_at DESC
                """,
                (user_id,)
            )
            result = cursor.fetchall()
        conn.close()
        return result
    
    @staticmethod
    def get_following_ids(user_id):
        conn = db.get_new_connection()
        if not conn:
            conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT following_id
                FROM followers
                WHERE follower_id = %s
                """,
                (user_id,)
            )
            result = [row['following_id'] for row in cursor.fetchall()]
        conn.close()
        return result
    
    @staticmethod
    def get_suggestions(user_id, limit=5):
        conn = db.get_new_connection()
        if not conn:
            conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT 
                    id,
                    fullname,
                    username,
                    profile_picture
                FROM users
                WHERE id != %s
                AND id NOT IN (
                    SELECT following_id
                    FROM followers
                    WHERE follower_id = %s
                )
                ORDER BY RAND()
                LIMIT %s
                """,
                (user_id, user_id, limit)
            )
            result = cursor.fetchall()
        conn.close()
        return result
    
    @staticmethod
    def get_following_with_fallback(user_id, min_count=5):
        following = FollowersModel.get_following(user_id)
        
        if len(following) >= min_count:
            return following
        
        needed = min_count - len(following)
        suggestions = FollowersModel.get_suggestions(user_id, needed)
        
        result = list(following)
        for suggestion in suggestions:
            suggestion['is_suggestion'] = True
            result.append(suggestion)
        
        return result
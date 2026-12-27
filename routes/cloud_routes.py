from flask import Blueprint, request, jsonify, send_from_directory
import os
import uuid
import time
from datetime import datetime
from werkzeug.utils import secure_filename
from models.db import db
import services.storage_service as storage
from services.jwt_service import verify_token

cloud_bp = Blueprint("cloud", __name__, url_prefix="/api/cloud")

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

# Storage limits
FREE_STORAGE_BYTES = 5 * 1024 * 1024  # 5MB


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def get_user_id_from_request():
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None
    token = auth_header.split(' ')[1]
    user_data = verify_token(token)
    if not user_data:
        return None
    return user_data.get('id')


def get_or_create_user_cloud(user_id):
    """Get or create user cloud storage record with 5MB free"""
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT id, user_id, total_storage, available_storage, updated_at FROM user_cloud WHERE user_id = %s",
            (user_id,)
        )
        cloud = cursor.fetchone()
        if cloud:
            return cloud
        
        # Create new user cloud with 5MB free
        cursor.execute(
            """
            INSERT INTO user_cloud (user_id, total_storage, available_storage, updated_at)
            VALUES (%s, %s, %s, NOW())
            """,
            (user_id, FREE_STORAGE_BYTES, FREE_STORAGE_BYTES)
        )
        conn.commit()
        
        cursor.execute(
            "SELECT id, user_id, total_storage, available_storage, updated_at FROM user_cloud WHERE user_id = %s",
            (user_id,)
        )
        return cursor.fetchone()


def format_bytes(bytes_val):
    if bytes_val < 1024:
        return f"{bytes_val} B"
    elif bytes_val < 1024 * 1024:
        return f"{bytes_val / 1024:.1f} KB"
    elif bytes_val < 1024 * 1024 * 1024:
        return f"{bytes_val / (1024 * 1024):.1f} MB"
    else:
        return f"{bytes_val / (1024 * 1024 * 1024):.2f} GB"


# ==========================================
# GET CLOUD STORAGE INFO
# ==========================================

@cloud_bp.route("/storage/info", methods=["GET"])
def get_storage_info():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        
        cloud = get_or_create_user_cloud(user_id)
        
        return jsonify({
            'success': True,
            'total_storage': cloud['total_storage'],
            'total_storage_display': format_bytes(cloud['total_storage']),
            'available_storage': cloud['available_storage'],
            'available_storage_display': format_bytes(cloud['available_storage']),
            'used_storage': cloud['total_storage'] - cloud['available_storage'],
            'used_storage_display': format_bytes(cloud['total_storage'] - cloud['available_storage'])
        }), 200
        
    except Exception as e:
        print("Error in get_storage_info:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# UPLOAD IMAGE TO CLOUD (WITH STORAGE CHECK)
# ==========================================

@cloud_bp.route("/upload", methods=["POST"])
def upload_cloud_image():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        
        if 'image' not in request.files:
            return jsonify({'success': False, 'message': 'No image file provided'}), 400
        
        file = request.files['image']
        if file.filename == '':
            return jsonify({'success': False, 'message': 'No file selected'}), 400
        
        if not allowed_file(file.filename):
            return jsonify({
                'success': False,
                'message': 'File type not allowed. Use PNG, JPG, JPEG, GIF, or WEBP'
            }), 400
        
        # Get file size
        file.seek(0, os.SEEK_END)
        file_size = file.tell()
        file.seek(0)
        
        # Check storage availability
        cloud = get_or_create_user_cloud(user_id)
        
        if cloud['available_storage'] < file_size:
            return jsonify({
                'success': False,
                'out_of_storage': True,
                'message': 'Not enough storage space',
                'available_storage': cloud['available_storage'],
                'available_storage_display': format_bytes(cloud['available_storage']),
                'file_size': file_size,
                'file_size_display': format_bytes(file_size)
            }), 402
        
        # Get note from form data
        note = request.form.get('note', '')
        
        # Generate unique filename
        timestamp = int(time.time())
        ext = file.filename.rsplit('.', 1)[1].lower()
        filename = secure_filename(f"cloud_{user_id}_{timestamp}_{uuid.uuid4().hex[:8]}.{ext}")

        # Save file (local folder or Cloudinary); keep the value for the database
        stored_path = storage.save(file, 'cloud_pictures', filename)
        
        # Update storage
        conn = db.get_connection()
        with conn.cursor() as cursor:
            # Deduct from available storage
            cursor.execute(
                """
                UPDATE user_cloud 
                SET available_storage = available_storage - %s, updated_at = NOW()
                WHERE user_id = %s
                """,
                (file_size, user_id)
            )
            
            # Save to cloud_pictures
            cursor.execute(
                """
                INSERT INTO cloud_pictures (user_id, filename, file_path, note, file_size, created_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                """,
                (user_id, filename, stored_path, note, file_size)
            )
            picture_id = cursor.lastrowid
            conn.commit()
        
        # Get updated storage info
        cloud = get_or_create_user_cloud(user_id)
        
        return jsonify({
            'success': True,
            'message': 'Image uploaded successfully',
            'picture_id': picture_id,
            'filename': filename,
            'file_path': stored_path,
            'note': note,
            'file_size': file_size,
            'file_size_display': format_bytes(file_size),
            'available_storage': cloud['available_storage'],
            'available_storage_display': format_bytes(cloud['available_storage'])
        }), 200
        
    except Exception as e:
        print("Error in upload_cloud_image:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# GET ALL CLOUD IMAGES
# ==========================================

@cloud_bp.route("/images", methods=["GET"])
def get_cloud_images():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, filename, file_path, note, file_size, created_at
                FROM cloud_pictures
                WHERE user_id = %s
                ORDER BY created_at DESC
                """,
                (user_id,)
            )
            images = cursor.fetchall()
            
            image_list = []
            for img in images:
                file_size = img.get('file_size', 0)
                image_list.append({
                    'id': img['id'],
                    'filename': img['filename'],
                    'file_path': img['file_path'],
                    'note': img.get('note', ''),
                    'file_size': file_size,
                    'file_size_text': format_bytes(file_size),
                    'created_at': img['created_at'].isoformat() if img['created_at'] else None
                })
            
            return jsonify({
                'success': True,
                'images': image_list,
                'count': len(image_list)
            }), 200
            
    except Exception as e:
        print("Error in get_cloud_images:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# DELETE CLOUD IMAGE (RESTORE STORAGE)
# ==========================================

@cloud_bp.route("/image/<int:picture_id>", methods=["DELETE"])
def delete_cloud_image(picture_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id, filename, file_path, file_size FROM cloud_pictures WHERE id = %s AND user_id = %s",
                (picture_id, user_id)
            )
            image = cursor.fetchone()
            if not image:
                return jsonify({'success': False, 'message': 'Image not found'}), 404
            
            # Delete the stored file (disk or Cloudinary)
            try:
                storage.delete(image['file_path'])
            except Exception:
                pass
            
            # Delete from database
            cursor.execute("DELETE FROM cloud_pictures WHERE id = %s", (picture_id,))
            
            # Restore storage
            cursor.execute(
                """
                UPDATE user_cloud 
                SET available_storage = available_storage + %s, updated_at = NOW()
                WHERE user_id = %s
                """,
                (image['file_size'] or 0, user_id)
            )
            conn.commit()
            
            return jsonify({
                'success': True,
                'message': 'Image deleted successfully',
                'storage_restored': image['file_size'] or 0
            }), 200
            
    except Exception as e:
        print("Error in delete_cloud_image:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500
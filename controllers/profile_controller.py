import os
import json
import uuid
from datetime import datetime
from flask import request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity
from werkzeug.utils import secure_filename

from services.profile_service import ProfileService
import services.storage_service as storage

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}


def get_user_id_from_identity(identity):
    import json
    if isinstance(identity, str):
        try:
            user_data = json.loads(identity)
            return user_data.get('id')
        except:
            try:
                return int(identity)
            except:
                return None
    elif isinstance(identity, dict):
        return identity.get('id')
    else:
        try:
            return int(identity)
        except:
            return None


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


@jwt_required()
def get_profile():
    try:
        current_user = get_jwt_identity()
        user_id = get_user_id_from_identity(current_user)
        
        if not user_id:
            return jsonify({
                'success': False,
                'message': 'Invalid token - no user ID'
            }), 401
        
        profile = ProfileService.get_profile(user_id)
        
        if profile:
            return jsonify(profile), 200
        else:
            return jsonify({
                'success': False,
                'message': 'User not found'
            }), 404
            
    except Exception as e:
        print("Error in get_profile:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@jwt_required()
def update_profile():
    try:
        current_user = get_jwt_identity()
        user_id = get_user_id_from_identity(current_user)
        
        if not user_id:
            return jsonify({
                'success': False,
                'message': 'Invalid token - no user ID'
            }), 401
        
        data = request.json
        result = ProfileService.update_profile(user_id, data)
        
        if result.get('success'):
            return jsonify(result), 200
        else:
            return jsonify(result), 400
            
    except Exception as e:
        print("Error in update_profile:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@jwt_required()
def upload_profile_picture():
    try:
        print("=== UPLOAD PROFILE PICTURE STARTED ===")
        
        current_user = get_jwt_identity()
        print(f"Current user identity: {current_user}")
        
        user_id = get_user_id_from_identity(current_user)
        print(f"User ID: {user_id}")
        
        if not user_id:
            return jsonify({
                'success': False,
                'message': 'Invalid token - no user ID'
            }), 401
        
        # Check if file was sent
        if 'profile_picture' not in request.files:
            print("No file in request.files")
            return jsonify({
                'success': False,
                'message': 'No file uploaded'
            }), 400
        
        file = request.files['profile_picture']
        print(f"File received: {file.filename}")
        
        if file.filename == '':
            print("Empty filename")
            return jsonify({
                'success': False,
                'message': 'No file selected'
            }), 400
        
        if not allowed_file(file.filename):
            print(f"File type not allowed: {file.filename}")
            return jsonify({
                'success': False,
                'message': 'Invalid file type. Use PNG, JPG, JPEG, GIF, or WEBP'
            }), 400
        
        # Get user info for filename
        profile = ProfileService.get_profile(user_id)
        username = profile.get('username', 'user') if profile else 'user'
        print(f"Username: {username}")
        
        # Generate unique filename
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        extension = file.filename.rsplit('.', 1)[1].lower()
        filename = f"{username}_{timestamp}_{uuid.uuid4().hex[:8]}.{extension}"
        print(f"Generated filename: {filename}")
        
        # Save file (local folder or Cloudinary) and keep the value for the database
        picture_url = storage.save(file, 'profile_pictures', filename)
        print(f"Picture saved: {picture_url}")
        print(f"Picture URL: {picture_url}")
        
        # ✅ FIX: Update database with profile picture path
        result = ProfileService.update_profile_picture(user_id, picture_url)
        print(f"Database update result: {result}")
        
        if result.get('success'):
            return jsonify({
                'success': True,
                'message': 'Profile picture uploaded successfully',
                'profile_picture': picture_url
            }), 200
        else:
            return jsonify({
                'success': False,
                'message': result.get('message', 'Failed to save profile picture to database')
            }), 500
        
    except Exception as e:
        print("Error in upload_profile_picture:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500
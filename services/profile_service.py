import services.storage_service as storage
from models.user_model import UserModel
import os


class ProfileService:
    
    @staticmethod
    def get_profile(user_id):
        user = UserModel.find_by_id(user_id)
        
        if not user:
            return None
        
        return {
            'id': user['id'],
            'fullname': user['fullname'],
            'username': user['username'],
            'email': user['email'],
            'bio': user.get('bio') or '',
            'profile_picture': user.get('profile_picture') or None,
            'is_verified': bool(user['is_verified']),
            'created_at': user['created_at'].strftime('%B %Y') if user['created_at'] else None
        }
    
    @staticmethod
    def update_profile(user_id, data):
        # Check username availability
        if 'username' in data and data['username']:
            if UserModel.check_username_exists(data['username'], user_id):
                return {
                    'success': False,
                    'message': 'Username already taken'
                }
        
        # Update profile
        success = UserModel.update_profile(user_id, data)
        
        if not success:
            return {
                'success': False,
                'message': 'No fields to update'
            }
        
        # Get updated user
        user = UserModel.find_by_id(user_id)
        
        return {
            'success': True,
            'message': 'Profile updated successfully',
            'user': {
                'id': user['id'],
                'fullname': user['fullname'],
                'username': user['username'],
                'email': user['email'],
                'bio': user.get('bio') or '',
                'profile_picture': user.get('profile_picture') or None,
                'is_verified': bool(user['is_verified'])
            }
        }
    
    @staticmethod
    def update_profile_picture(user_id, picture_path):
        """Update only the profile picture in database"""
        # Get current user to find old picture
        user = UserModel.find_by_id(user_id)
        old_picture = user.get('profile_picture') if user else None
        
        # Update database with new picture
        success = UserModel.update_profile_picture(user_id, picture_path)
        
        if success:
            # If there was an old picture and it exists, delete it
            if old_picture:
                try:
                    if old_picture != picture_path and storage.delete(old_picture):
                        print(f"Deleted old profile picture: {old_picture}")
                except Exception as e:
                    print(f"Error deleting old profile picture: {e}")
            
            return {
                'success': True,
                'message': 'Profile picture updated',
                'profile_picture': picture_path
            }
        else:
            return {
                'success': False,
                'message': 'Failed to update profile picture'
            }
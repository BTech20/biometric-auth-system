import os
from flask import Flask, request, jsonify
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
import torch
import torch.nn as nn
import torch.nn.functional as F
from torchvision.models import resnet50, resnet18
import torchvision.transforms as T
from PIL import Image
import io
import base64
import numpy as np
from datetime import datetime, timedelta
import jwt

app = Flask(__name__)
CORS(app, resources={r'/*': {'origins': '*', 'methods': ['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'], 'allow_headers': ['Content-Type', 'Authorization']}})

# Set SECRET_KEY in the Railway service variables. Changing it signs everyone out.
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or 'dev-only-insecure-key'
if not os.environ.get('SECRET_KEY'):
    print(' WARNING: SECRET_KEY is not set; using an insecure development key')
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///biometric_auth.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)

device = "cuda" if torch.cuda.is_available() else "cpu"

# Database Models
class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(200))
    multimodal_hash = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login = db.Column(db.DateTime)
    is_active = db.Column(db.Boolean, default=True)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

class AuthenticationLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)
    success = db.Column(db.Boolean)
    hamming_distance = db.Column(db.Float)
    auth_method = db.Column(db.String(50))

# Auto-create database tables on startup (must run after the models above are defined,
# otherwise create_all() sees no tables and a fresh database is left empty).
with app.app_context():
    db.create_all()
    print(' Database tables initialized')

# Neural Network Models
class MarginCosineHead(nn.Module):
    def __init__(self, feature_dim, num_classes, scale=30.0, margin=0.35):
        super().__init__()
        self.scale = scale
        self.margin = margin
        self.weight = nn.Parameter(torch.randn(num_classes, feature_dim))
        nn.init.xavier_uniform_(self.weight)

    def forward(self, embeddings, labels=None):
        W = F.normalize(self.weight, dim=1)
        x = F.normalize(embeddings, dim=1)
        cosine = torch.matmul(x, W.t())
        if labels is None:
            return cosine * self.scale
        one_hot = F.one_hot(labels, num_classes=W.size(0)).float().to(embeddings.device)
        logits = cosine - one_hot * self.margin
        return logits * self.scale

class MultimodalHashNet(nn.Module):
    def __init__(self, num_classes=1000, hash_bits=128, pretrained=True):
        super().__init__()
        self.face_model = resnet50(weights="IMAGENET1K_V2" if pretrained else None)
        self.face_model.fc = nn.Identity()
        
        self.fp_model = resnet18(weights="IMAGENET1K_V1" if pretrained else None)
        old_conv = self.fp_model.conv1
        self.fp_model.conv1 = nn.Conv2d(1, old_conv.out_channels,
            kernel_size=old_conv.kernel_size, stride=old_conv.stride,
            padding=old_conv.padding, bias=False)
        self.fp_model.fc = nn.Identity()
        
        self.fusion = nn.Sequential(
            nn.Linear(2048 + 512, 1024),
            nn.BatchNorm1d(1024),
            nn.ReLU(inplace=True)
        )
        self.hash_layer = nn.Linear(1024, hash_bits)
        self.margin_head = MarginCosineHead(hash_bits, num_classes)

    def forward(self, face, fp, labels=None):
        f_face = self.face_model(face)
        f_fp = self.fp_model(fp)
        fused = torch.cat([f_face, f_fp], dim=1)
        fused = self.fusion(fused)
        h = torch.tanh(self.hash_layer(fused))
        logits = None if labels is None else self.margin_head(h, labels)
        return h, logits

# ---------------------------------------------------------------------------
# Trained weights. Exported by training/biohash (export_checkpoint), format "biohash-v1".
#   MODEL_PATH    local path of the checkpoint (default: models/model_backend.pth)
#   MODEL_URL     optional https URL to download it from at start-up (e.g. a GitHub Release asset)
#   MODEL_SHA256  optional; if set, the file must match it or the app refuses to load it
# Without a checkpoint the app still runs, but with ImageNet backbones and a RANDOM hash
# layer, and /api/health reports "weights": "untrained".
# ---------------------------------------------------------------------------
import hashlib
import urllib.request

MODEL_PATH = os.environ.get('MODEL_PATH', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'models', 'model_backend.pth'))
MODEL_URL = os.environ.get('MODEL_URL')
MODEL_SHA256 = (os.environ.get('MODEL_SHA256') or '').strip().lower()
DEFAULT_THRESHOLD = int(os.environ.get('HAMMING_THRESHOLD', 15))


def _sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def load_model():
    """Returns (model, info). Never silently serves different weights than the ones configured."""
    if MODEL_URL and not os.path.exists(MODEL_PATH):
        os.makedirs(os.path.dirname(MODEL_PATH), exist_ok=True)
        print(f' Downloading model weights from {MODEL_URL}')
        tmp = MODEL_PATH + '.part'
        urllib.request.urlretrieve(MODEL_URL, tmp)
        os.replace(tmp, MODEL_PATH)
    if os.path.exists(MODEL_PATH):
        digest = _sha256(MODEL_PATH)
        if MODEL_SHA256 and digest != MODEL_SHA256:
            raise RuntimeError(f'Model checksum mismatch: expected {MODEL_SHA256}, got {digest}')
        ck = torch.load(MODEL_PATH, map_location='cpu', weights_only=False)
        if ck.get('format') != 'biohash-v1' or ck.get('modality', 'fused') != 'fused':
            raise RuntimeError('Unsupported checkpoint: expected a fused biohash-v1 checkpoint')
        m = MultimodalHashNet(num_classes=1, hash_bits=ck['hash_bits'], pretrained=False)
        missing, unexpected = m.load_state_dict(ck['state_dict'], strict=False)
        missing = [k for k in missing if not k.startswith('margin_head.')]
        if missing or unexpected:
            raise RuntimeError(f'Checkpoint does not match the model: missing={missing} unexpected={unexpected}')
        info = {'weights': 'trained', 'sha256': digest, 'hash_bits': ck['hash_bits'],
                'threshold': ck.get('threshold', DEFAULT_THRESHOLD),
                'git_commit': (ck.get('environment') or {}).get('git_commit'),
                'protocol': (ck.get('config') or {}).get('protocol')}
        print(f' Loaded trained weights {digest[:12]} ({ck["hash_bits"]} bits)')
    else:
        pretrained = os.environ.get('PRETRAINED_BACKBONES', '1') != '0'
        m = MultimodalHashNet(num_classes=1000, hash_bits=128, pretrained=pretrained)
        info = {'weights': 'untrained', 'sha256': None, 'hash_bits': 128, 'threshold': DEFAULT_THRESHOLD}
        print(' WARNING: no trained checkpoint found; serving an UNTRAINED hash layer')
    return m.to(device).eval(), info


model, MODEL_INFO = load_model()
if 'HAMMING_THRESHOLD' in os.environ:
    MODEL_INFO['threshold'] = DEFAULT_THRESHOLD

face_transform = T.Compose([
    T.Resize((112, 112)),
    T.ToTensor(),
    T.Normalize([0.5, 0.5, 0.5], [0.5, 0.5, 0.5])
])

fp_transform = T.Compose([
    T.Grayscale(num_output_channels=1),
    T.Resize((112, 112)),
    T.ToTensor(),
    T.Normalize([0.5], [0.5])
])

def decode_base64_image(base64_string):
    if ',' in base64_string:
        base64_string = base64_string.split(',')[1]
    image_data = base64.b64decode(base64_string)
    return Image.open(io.BytesIO(image_data))

def generate_hash(face_img, fp_img):
    with torch.no_grad():
        if face_img.mode != 'RGB':
            face_img = face_img.convert('RGB')
        face_tensor = face_transform(face_img).unsqueeze(0).to(device)
        fp_tensor = fp_transform(fp_img).unsqueeze(0).to(device)
        h, _ = model(face_tensor, fp_tensor, labels=None)
        return (h > 0).float().cpu().squeeze(0).numpy()

def hamming_distance(hash1, hash2):
    return np.sum(hash1 != hash2)

def hash_to_string(hash_array):
    return ','.join(map(str, hash_array.astype(int).tolist()))

def string_to_hash(hash_string):
    return np.array([float(x) for x in hash_string.split(',')])

def generate_token(user_id):
    payload = {'user_id': user_id, 'exp': datetime.utcnow() + timedelta(hours=24)}
    return jwt.encode(payload, app.config['SECRET_KEY'], algorithm='HS256')

def verify_token(token):
    try:
        payload = jwt.decode(token, app.config['SECRET_KEY'], algorithms=['HS256'])
        return payload['user_id']
    except:
        return None

@app.route('/api/health', methods=['GET'])
def health_check():
    return jsonify({'status': 'healthy', 'model_loaded': MODEL_INFO['weights'] == 'trained',
                    'device': device, 'model': MODEL_INFO})

@app.route('/api/register', methods=['POST'])
def register():
    try:
        data = request.json
        if not all(k in data for k in ['username', 'email', 'password', 'face_image', 'fingerprint_image']):
            return jsonify({'error': 'Missing required fields'}), 400
        if User.query.filter_by(username=data['username']).first():
            return jsonify({'error': 'Username already exists'}), 400
        if User.query.filter_by(email=data['email']).first():
            return jsonify({'error': 'Email already exists'}), 400
        
        face_img = decode_base64_image(data['face_image'])
        fp_img = decode_base64_image(data['fingerprint_image'])
        multimodal_hash = generate_hash(face_img, fp_img)
        
        user = User(username=data['username'], email=data['email'],
                   multimodal_hash=hash_to_string(multimodal_hash))
        user.set_password(data['password'])
        db.session.add(user)
        db.session.commit()
        
        token = generate_token(user.id)
        return jsonify({'message': 'User registered successfully',
                       'user_id': user.id, 'username': user.username, 'token': token}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/login', methods=['POST'])
def login():
    try:
        data = request.json
        if 'username' in data and 'password' in data:
            user = User.query.filter_by(username=data['username']).first()
            if not user or not user.check_password(data['password']):
                return jsonify({'error': 'Invalid credentials'}), 401
            if not user.is_active:
                return jsonify({'error': 'Account is inactive'}), 403
            user.last_login = datetime.utcnow()
            db.session.commit()
            token = generate_token(user.id)
            return jsonify({'message': 'Login successful', 'user_id': user.id,
                          'username': user.username, 'token': token, 'auth_method': 'password'})
        
        elif 'face_image' in data and 'fingerprint_image' in data:
            face_img = decode_base64_image(data['face_image'])
            fp_img = decode_base64_image(data['fingerprint_image'])
            input_hash = generate_hash(face_img, fp_img)
            
            best_match = None
            min_distance = float('inf')
            threshold = data.get('threshold', MODEL_INFO['threshold'])
            
            for user in User.query.filter_by(is_active=True).all():
                if user.multimodal_hash:
                    stored_hash = string_to_hash(user.multimodal_hash)
                    distance = hamming_distance(input_hash, stored_hash)
                    if distance < min_distance:
                        min_distance = distance
                        best_match = user
            
            if best_match:
                log = AuthenticationLog(user_id=best_match.id, success=(min_distance <= threshold),
                                      hamming_distance=float(min_distance), auth_method='multimodal')
                db.session.add(log)
            
            if best_match and min_distance <= threshold:
                best_match.last_login = datetime.utcnow()
                db.session.commit()
                token = generate_token(best_match.id)
                return jsonify({'message': 'Biometric authentication successful',
                              'user_id': best_match.id, 'username': best_match.username,
                              'token': token, 'hamming_distance': float(min_distance),
                              'auth_method': 'biometric'})
            else:
                db.session.commit()
                return jsonify({'error': 'Biometric authentication failed',
                              'hamming_distance': float(min_distance) if best_match else None}), 401
        else:
            return jsonify({'error': 'Invalid login method'}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/verify', methods=['POST'])
def verify():
    try:
        data = request.json
        auth_header = request.headers.get('Authorization')
        if not auth_header:
            return jsonify({'error': 'No authorization token provided'}), 401
        
        token = auth_header.split(' ')[1]
        user_id = verify_token(token)
        if not user_id:
            return jsonify({'error': 'Invalid token'}), 401
        
        user = User.query.get(user_id)
        if not user:
            return jsonify({'error': 'User not found'}), 404
        
        face_img = decode_base64_image(data['face_image'])
        fp_img = decode_base64_image(data['fingerprint_image'])
        input_hash = generate_hash(face_img, fp_img)
        stored_hash = string_to_hash(user.multimodal_hash)
        distance = hamming_distance(input_hash, stored_hash)
        threshold = data.get('threshold', MODEL_INFO['threshold'])
        
        log = AuthenticationLog(user_id=user.id, success=(distance <= threshold),
                              hamming_distance=float(distance), auth_method='verification')
        db.session.add(log)
        db.session.commit()
        
        return jsonify({'verified': bool(distance <= threshold), 'hamming_distance': float(distance),
                       'threshold': threshold, 'username': user.username})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/user/profile', methods=['GET'])
def get_profile():
    try:
        auth_header = request.headers.get('Authorization')
        if not auth_header:
            return jsonify({'error': 'No authorization token provided'}), 401
        token = auth_header.split(' ')[1]
        user_id = verify_token(token)
        if not user_id:
            return jsonify({'error': 'Invalid token'}), 401
        user = User.query.get(user_id)
        if not user:
            return jsonify({'error': 'User not found'}), 404
        logs = AuthenticationLog.query.filter_by(user_id=user.id).order_by(
            AuthenticationLog.timestamp.desc()).limit(10).all()
        return jsonify({
            'user_id': user.id, 'username': user.username, 'email': user.email,
            'created_at': user.created_at.isoformat(),
            'last_login': user.last_login.isoformat() if user.last_login else None,
            'is_active': user.is_active,
            'recent_logins': [{'timestamp': log.timestamp.isoformat(), 'success': log.success,
                             'hamming_distance': log.hamming_distance, 'auth_method': log.auth_method}
                            for log in logs]
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/stats', methods=['GET'])
def get_stats():
    try:
        token = request.headers.get('Authorization', '').replace('Bearer ', '')
        user_id = verify_token(token)
        if not user_id:
            return jsonify({'error': 'Invalid token'}), 401
        
        user = User.query.get(user_id)
        if not user:
            return jsonify({'error': 'User not found'}), 404
        
        # User-specific stats (for all users)
        user_logs = AuthenticationLog.query.filter_by(user_id=user.id).all()
        total_attempts = len(user_logs)
        successful_attempts = sum(1 for log in user_logs if log.success)
        
        # Calculate average Hamming distance
        hamming_distances = [log.hamming_distance for log in user_logs if log.hamming_distance is not None]
        avg_hamming = sum(hamming_distances) / len(hamming_distances) if hamming_distances else 0
        
        response = {
            'user_stats': {
                'total_attempts': total_attempts,
                'successful_attempts': successful_attempts,
                'success_rate': (successful_attempts / total_attempts * 100) if total_attempts > 0 else 0,
                'avg_hamming_distance': avg_hamming,
                'best_match': min(hamming_distances) if hamming_distances else None,
                'worst_match': max(hamming_distances) if hamming_distances else None
            }
        }
        
        # System-wide stats (only for admin users)
        if user.username.lower() in ['sinkalaboyd', 'boyd sinkala'] or user.email.lower() == 'sinkalaboyd@gmail.com':
            total_users = User.query.count()
            active_users = User.query.filter_by(is_active=True).count()
            total_auth_attempts = AuthenticationLog.query.count()
            successful_auth = AuthenticationLog.query.filter_by(success=True).count()
            
            response['system_stats'] = {
                'total_users': total_users,
                'active_users': active_users,
                'total_authentications': total_auth_attempts,
                'successful_authentications': successful_auth,
                'success_rate': (successful_auth / total_auth_attempts * 100) if total_auth_attempts > 0 else 0
            }
        
        return jsonify(response)
    except Exception as e:
        return jsonify({'error': str(e)}), 500
if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)





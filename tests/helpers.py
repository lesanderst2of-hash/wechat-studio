import hashlib
import struct
import zlib
from datetime import datetime, timezone
from pathlib import Path

NOW = datetime(2026, 10, 19, 4, tzinfo=timezone.utc)


def fixture(root):
    root = Path(root)
    def chunk(t, b):
        return struct.pack('!I', len(b)) + t + b + struct.pack('!I', zlib.crc32(t+b))
    image = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', 2, 2, 8, 2, 0, 0, 0))
             + chunk(b'IDAT', zlib.compress((b'\0' + b'\x80\x90\xa0' * 2) * 2))
             + chunk(b'IEND', b''))
    (root / 'cover.png').write_bytes(image)
    return {
        'id': 'test-article', 'title': '结构化输出：先定字段，再核对事实',
        'abstract': '一篇离线文档解读，说明结构约束与事实核对的区别。',
        'category': 'ai_tools', 'author': '内容作者', 'ai_assisted': True,
        'originality_declaration': False,
        'sections': [{'heading': '先定义字段', 'paragraphs': [
            '官方资料描述了用 JSON schema 约束输出结构的方式。结构化输出能帮助应用按约定读取字段。',
            '文章只根据资料组织内容，没有执行性能测试。接入具体业务时仍需人工核对结果，并为缺失值保留空间。']}],
        'claims': [{'text': 'format 可以接收 JSON schema。', 'source_ids': ['doc'],
                    'evidence_quote': 'format parameter accepts a JSON schema'}],
        'sources': [{'id': 'doc', 'title': 'Structured outputs',
                     'url': 'https://docs.ollama.com/capabilities/structured-outputs',
                     'publisher': 'Ollama', 'published_at': None,
                     'retrieved_at': '2026-10-19T00:00:00+00:00', 'origin_id': 'ollama',
                     'primary': True, 'verified': True, 'kind': 'primary_document',
                     'excerpt': 'The format parameter accepts a JSON schema.'}],
        'assets': [{'id': 'cover', 'role': 'cover', 'path': 'cover.png',
                    'sha256': hashlib.sha256(image).hexdigest(), 'scope': 'wechat',
                    'license': 'self_created', 'license_basis': '测试程序自制几何图，无第三方素材',
                    'owner': '项目测试', 'source_url': None}]
    }


def config(**updates):
    return {'body_min_chars': 20, 'body_max_chars': 1500, **updates}

"""Read-only GitHub storage inventory using the user's existing gh authentication."""
import json
import re
import subprocess

REPOSITORY = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')

def _api(path):
    try:
        result = subprocess.run(['gh', 'api', path], capture_output=True, text=True, timeout=30, check=True)
        return json.loads(result.stdout)
    except FileNotFoundError as exc:
        raise RuntimeError('GitHub CLI(gh)가 필요합니다.') from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('GitHub 조회 시간이 초과됐습니다.') from exc
    except (subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        raise RuntimeError('GitHub 조회 실패: 로그인 및 저장소 권한을 확인하세요.') from exc

def report(repository, limit=30):
    if not isinstance(repository, str) or not REPOSITORY.fullmatch(repository):
        raise ValueError('저장소를 owner/name 형식으로 입력하세요.')
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError('limit은 1~100이어야 합니다.')
    repo = _api('repos/' + repository)
    artifacts = _api('repos/' + repository + '/actions/artifacts?per_page=' + str(limit) + '&page=1')
    items = [{'id': a['id'], 'name': a['name'], 'bytes': a.get('size_in_bytes'),
              'expired': a.get('expired'), 'expiresAt': a.get('expires_at'),
              'createdAt': a.get('created_at')} for a in artifacts.get('artifacts', [])]
    return {'repository': repo['full_name'], 'repositorySizeKiB': repo.get('size'),
            'artifactCount': artifacts.get('total_count'), 'artifacts': items,
            'returnedArtifactBytes': sum(x['bytes'] or 0 for x in items),
            'artifactsTruncated': artifacts.get('total_count', 0) > len(items),
            'note': '저장소 크기는 GitHub 제공 수치이며 Actions 산출물 및 LFS 과금 사용량과 별개입니다. 삭제하지 않습니다.'}

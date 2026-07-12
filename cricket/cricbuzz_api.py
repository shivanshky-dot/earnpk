"""
CricAPI Wrapper (cricapi.com)
Reliable cricket data API with clean JSON responses
"""
import requests
import logging
import time
from datetime import datetime

logger = logging.getLogger(__name__)

BASE_URL = "https://api.cricapi.com/v1"


class CricbuzzAPI:
    """Named CricbuzzAPI for compatibility - uses CricAPI"""
    
    @staticmethod
    def _safe_get(url, max_retries=2, timeout=15):
        """Safe GET with retry"""
        for attempt in range(max_retries):
            try:
                logger.info(f"🏏 API Call: {url.split('?')[0]}")
                r = requests.get(url, timeout=timeout)
                logger.info(f"🏏 Status: {r.status_code}")
                
                if r.status_code == 200:
                    try:
                        data = r.json()
                        if data.get('status') == 'success':
                            return data
                        else:
                            logger.warning(f"🏏 API status: {data.get('status')} | Info: {data.get('info', {})}")
                            return data
                    except Exception as e:
                        logger.error(f"🏏 JSON error: {e}")
                        return None
                else:
                    logger.error(f"🏏 HTTP {r.status_code}: {r.text[:300]}")
                    return None
            except Exception as e:
                logger.error(f"🏏 Exception: {e}")
                if attempt < max_retries - 1:
                    time.sleep(2)
        return None
    
    @staticmethod
    def get_current_matches(api_key):
        """Get all currently in-progress matches"""
        if not api_key:
            return []
        url = f"{BASE_URL}/currentMatches?apikey={api_key}&offset=0"
        data = CricbuzzAPI._safe_get(url)
        if data and data.get('status') == 'success':
            matches = data.get('data', []) or []
            parsed = []
            for m in matches:
                p = CricbuzzAPI._parse_match(m)
                if p.get('match_id'):
                    parsed.append(p)
            logger.info(f"🏏 Current matches: {len(parsed)}")
            return parsed
        return []
    
    @staticmethod
    def get_matches_list(api_key, offset=0):
        """Get all matches (mixed - live, upcoming, completed)"""
        if not api_key:
            return []
        url = f"{BASE_URL}/matches?apikey={api_key}&offset={offset}"
        data = CricbuzzAPI._safe_get(url)
        if data and data.get('status') == 'success':
            matches = data.get('data', []) or []
            parsed = []
            for m in matches:
                p = CricbuzzAPI._parse_match(m)
                if p.get('match_id'):
                    parsed.append(p)
            logger.info(f"🏏 Matches list: {len(parsed)}")
            return parsed
        return []
    
    @staticmethod
    def get_live_matches(api_key):
        """Get live matches"""
        all_current = CricbuzzAPI.get_current_matches(api_key)
        live = [m for m in all_current if m.get('status') == 'live']
        return live
    
    @staticmethod
    def get_upcoming_matches(api_key):
        """Get upcoming matches"""
        all_matches = CricbuzzAPI.get_matches_list(api_key, 0)
        upcoming = [m for m in all_matches if m.get('status') == 'upcoming']
        return upcoming[:20]
    
    @staticmethod
    def get_recent_matches(api_key):
        """Get recently completed matches"""
        all_matches = CricbuzzAPI.get_matches_list(api_key, 0)
        recent = [m for m in all_matches if m.get('status') == 'completed']
        return recent[:10]
    
    @staticmethod
    def get_match_info(api_key, match_id):
        """Get detailed match info"""
        if not api_key or not match_id:
            return None
        url = f"{BASE_URL}/match_info?apikey={api_key}&id={match_id}"
        data = CricbuzzAPI._safe_get(url)
        if data and data.get('status') == 'success':
            return data.get('data', {})
        return None
    
    @staticmethod
    def _parse_match(m):
        """Parse a match from CricAPI response format with FIXED status detection"""
        try:
            if not m or not isinstance(m, dict):
                return {}
            
            match_id = str(m.get('id', ''))
            if not match_id:
                return {}
            
            name = m.get('name', '') or ''
            match_type = m.get('matchType', '') or ''
            status_text = m.get('status', '') or ''
            venue = m.get('venue', '') or ''
            date = m.get('date', '') or ''
            date_time_gmt = m.get('dateTimeGMT', '') or ''
            
            teams = m.get('teams', []) or []
            team1_name = teams[0] if len(teams) > 0 else ''
            team2_name = teams[1] if len(teams) > 1 else ''
            
            team_info = m.get('teamInfo', []) or []
            team1_short = ''
            team2_short = ''
            team1_flag = ''
            team2_flag = ''
            for t in team_info:
                if t.get('name') == team1_name:
                    team1_short = t.get('shortname', '') or (team1_name[:3].upper() if team1_name else '')
                    team1_flag = t.get('img', '') or ''
                elif t.get('name') == team2_name:
                    team2_short = t.get('shortname', '') or (team2_name[:3].upper() if team2_name else '')
                    team2_flag = t.get('img', '') or ''
            
            if not team1_short and team1_name:
                team1_short = team1_name[:3].upper()
            if not team2_short and team2_name:
                team2_short = team2_name[:3].upper()
            
            if not team1_short:
                team1_short = 'T1'
            if not team2_short:
                team2_short = 'T2'
            
            # Scores
            score = m.get('score', []) or []
            team1_score = ''
            team1_wickets = ''
            team1_overs = ''
            team2_score = ''
            team2_wickets = ''
            team2_overs = ''
            
            for s in score:
                inning = s.get('inning', '') or ''
                runs = s.get('r', 0) or 0
                wickets = s.get('w', 0) or 0
                overs = s.get('o', 0) or 0
                if team1_name and team1_name.lower() in inning.lower():
                    if not team1_score:
                        team1_score = str(runs)
                        team1_wickets = str(wickets)
                        team1_overs = str(overs)
                elif team2_name and team2_name.lower() in inning.lower():
                    if not team2_score:
                        team2_score = str(runs)
                        team2_wickets = str(wickets)
                        team2_overs = str(overs)
            
            # ═══ IMPROVED STATUS DETECTION ═══
            match_started = m.get('matchStarted', False)
            match_ended = m.get('matchEnded', False)
            status_lower = status_text.lower()
            
            completed_keywords = ['won by', 'win by', 'beat by', 'drawn', 'tied', 
                                  'no result', 'abandon', 'cancel', 'washed', 
                                  'match tied', 'awarded']
            live_keywords = ['need', 'require', 'trail', 'lead by', 
                            'innings break', 'drinks break', 'lunch break', 
                            'tea break', 'stump', 'opt to', 'chose to', 
                            'elected to', 'in progress']
            upcoming_keywords = ['match starts', 'match will', 'yet to begin', 
                                'scheduled to begin', 'preview']
            
            # Priority-based status detection
            if match_ended:
                status = 'completed'
            elif any(kw in status_lower for kw in completed_keywords):
                status = 'completed'
            elif any(kw in status_lower for kw in upcoming_keywords):
                status = 'upcoming'
            elif any(kw in status_lower for kw in live_keywords):
                status = 'live'
            elif match_started and (team1_score or team2_score):
                status = 'live'
            elif match_started:
                status = 'live'
            else:
                status = 'upcoming'
            
            # Convert date to timestamp
            start_time = 0
            try:
                if date_time_gmt:
                    dt = datetime.strptime(date_time_gmt, '%Y-%m-%dT%H:%M:%S')
                    start_time = int(dt.timestamp() * 1000)
                    
                    # Auto-correct: if match is >2 days old and not completed, mark completed
                    now_ts = int(datetime.utcnow().timestamp() * 1000)
                    two_days_ms = 2 * 86400 * 1000
                    if start_time < (now_ts - two_days_ms) and status != 'completed':
                        status = 'completed'
                    
                    # Auto-correct: if match is >3 hours in future, definitely upcoming
                    three_hours_ms = 3 * 3600 * 1000
                    if start_time > (now_ts + three_hours_ms) and status == 'live':
                        status = 'upcoming'
            except Exception:
                pass
            
            series_name = m.get('series', '') or (match_type.upper() + ' Match' if match_type else 'Cricket Match')
            
            return {
                'match_id': match_id,
                'series_name': series_name,
                'match_desc': name,
                'match_format': match_type.upper() if match_type else 'MATCH',
                'team1_name': team1_name,
                'team1_short': team1_short,
                'team1_flag': team1_flag,
                'team1_score': team1_score,
                'team1_wickets': team1_wickets,
                'team1_overs': team1_overs,
                'team2_name': team2_name,
                'team2_short': team2_short,
                'team2_flag': team2_flag,
                'team2_score': team2_score,
                'team2_wickets': team2_wickets,
                'team2_overs': team2_overs,
                'status': status,
                'state': 'Live' if status == 'live' else ('Complete' if status == 'completed' else 'Preview'),
                'status_text': status_text,
                'venue': venue,
                'start_time': start_time,
            }
        except Exception as e:
            logger.error(f"🏏 _parse_match error: {e}")
            return {}

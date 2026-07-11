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
    """Named CricbuzzAPI to maintain compatibility - actually uses CricAPI now"""
    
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
                            logger.error(f"🏏 API returned: {data.get('status')} - {data.get('info', {}).get('hitsToday', 'N/A')}")
                            return data  # Return anyway to check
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
            return [CricbuzzAPI._parse_match(m) for m in matches]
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
            return [CricbuzzAPI._parse_match(m) for m in matches]
        return []
    
    @staticmethod
    def get_live_matches(api_key):
        """Get live matches (from currentMatches)"""
        all_current = CricbuzzAPI.get_current_matches(api_key)
        return [m for m in all_current if m.get('status') == 'live']
    
    @staticmethod
    def get_upcoming_matches(api_key):
        """Get upcoming matches from full list"""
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
        """Parse a match from CricAPI response format"""
        try:
            if not m or not isinstance(m, dict):
                return {}
            
            match_id = str(m.get('id', ''))
            name = m.get('name', '')  # e.g., "India vs Australia"
            match_type = m.get('matchType', '')  # t20, odi, test
            status_text = m.get('status', '')
            venue = m.get('venue', '')
            date = m.get('date', '')
            date_time_gmt = m.get('dateTimeGMT', '')
            
            # Teams
            teams = m.get('teams', []) or []
            team1_name = teams[0] if len(teams) > 0 else ''
            team2_name = teams[1] if len(teams) > 1 else ''
            
            # Short names
            team_info = m.get('teamInfo', []) or []
            team1_short = ''
            team2_short = ''
            team1_flag = ''
            team2_flag = ''
            for t in team_info:
                if t.get('name') == team1_name:
                    team1_short = t.get('shortname', '') or team1_name[:3].upper()
                    team1_flag = t.get('img', '')
                elif t.get('name') == team2_name:
                    team2_short = t.get('shortname', '') or team2_name[:3].upper()
                    team2_flag = t.get('img', '')
            
            if not team1_short:
                team1_short = team1_name[:3].upper() if team1_name else 'T1'
            if not team2_short:
                team2_short = team2_name[:3].upper() if team2_name else 'T2'
            
            # Scores
            score = m.get('score', []) or []
            team1_score = ''
            team1_wickets = ''
            team1_overs = ''
            team2_score = ''
            team2_wickets = ''
            team2_overs = ''
            
            for s in score:
                inning = s.get('inning', '')
                runs = s.get('r', 0)
                wickets = s.get('w', 0)
                overs = s.get('o', 0)
                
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
            
            # Determine status
            match_started = m.get('matchStarted', False)
            match_ended = m.get('matchEnded', False)
            
            if match_ended:
                status = 'completed'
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
            except Exception:
                pass
            
            # Series name
            series_name = m.get('series', '') or match_type.upper() + ' Match'
            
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

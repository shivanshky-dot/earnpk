"""
Cricbuzz API Wrapper (RapidAPI)
Handles all cricket data fetching with retry logic and error handling
"""
import requests
import logging
import time

logger = logging.getLogger(__name__)

BASE_URL = "https://unofficial-cricbuzz.p.rapidapi.com"
API_HOST = "unofficial-cricbuzz.p.rapidapi.com"


class CricbuzzAPI:
    
    @staticmethod
    def _headers(api_key):
        return {
            "Content-Type": "application/json",
            "x-rapidapi-host": API_HOST,
            "x-rapidapi-key": api_key
        }
    
    @staticmethod
    def _safe_get(url, api_key, max_retries=2, timeout=15):
        """Safe GET request with retry logic"""
        last_error = None
        for attempt in range(max_retries):
            try:
                r = requests.get(url, headers=CricbuzzAPI._headers(api_key), timeout=timeout)
                if r.status_code == 200:
                    return r.json()
                elif r.status_code == 429:
                    logger.warning("Cricket API rate limit hit")
                    time.sleep(2)
                    continue
                else:
                    logger.error(f"Cricket API {r.status_code}: {url}")
                    last_error = f"HTTP {r.status_code}"
            except requests.exceptions.Timeout:
                last_error = "timeout"
                logger.error(f"Cricket API timeout: {url}")
            except Exception as e:
                last_error = str(e)
                logger.error(f"Cricket API error: {e}")
            if attempt < max_retries - 1:
                time.sleep(1)
        return None
    
    @staticmethod
    def get_live_matches(api_key):
        """Get all currently live matches"""
        if not api_key:
            return []
        data = CricbuzzAPI._safe_get(f"{BASE_URL}/matches/v1/live", api_key)
        return CricbuzzAPI._parse_matches(data) if data else []
    
    @staticmethod
    def get_upcoming_matches(api_key):
        """Get upcoming matches"""
        if not api_key:
            return []
        data = CricbuzzAPI._safe_get(f"{BASE_URL}/matches/v1/upcoming", api_key)
        return CricbuzzAPI._parse_matches(data) if data else []
    
    @staticmethod
    def get_recent_matches(api_key):
        """Get recent completed matches"""
        if not api_key:
            return []
        data = CricbuzzAPI._safe_get(f"{BASE_URL}/matches/v1/recent", api_key)
        return CricbuzzAPI._parse_matches(data) if data else []
    
    @staticmethod
    def get_match_info(api_key, match_id):
        """Get detailed match info + live score"""
        if not api_key or not match_id:
            return None
        return CricbuzzAPI._safe_get(f"{BASE_URL}/mcenter/v1/{match_id}", api_key)
    
    @staticmethod
    def _parse_matches(data):
        """Parse Cricbuzz response into clean match list"""
        matches = []
        if not data or not isinstance(data, dict):
            return matches
        
        try:
            type_matches = data.get('typeMatches', []) or []
            for type_match in type_matches:
                series_matches = type_match.get('seriesMatches', []) or []
                for series in series_matches:
                    series_data = series.get('seriesAdWrapper', {})
                    if not series_data:
                        continue
                    series_name = series_data.get('seriesName', '') or ''
                    for m in series_data.get('matches', []) or []:
                        try:
                            parsed = CricbuzzAPI._parse_single_match(m, series_name)
                            if parsed and parsed.get('match_id'):
                                matches.append(parsed)
                        except Exception as e:
                            logger.error(f"parse single match error: {e}")
                            continue
        except Exception as e:
            logger.error(f"_parse_matches error: {e}")
        return matches
    
    @staticmethod
    def _parse_single_match(m, series_name):
        """Parse one match from response"""
        info = m.get('matchInfo', {}) or {}
        score = m.get('matchScore', {}) or {}
        
        team1 = info.get('team1', {}) or {}
        team2 = info.get('team2', {}) or {}
        
        # Extract scores safely
        t1_score_data = score.get('team1Score', {}) or {}
        t2_score_data = score.get('team2Score', {}) or {}
        
        t1_inngs = t1_score_data.get('inngs1', {}) or {}
        t2_inngs = t2_score_data.get('inngs1', {}) or {}
        
        # Use later innings if available
        if t1_score_data.get('inngs2'):
            t1_inngs = t1_score_data.get('inngs2', {}) or t1_inngs
        if t2_score_data.get('inngs2'):
            t2_inngs = t2_score_data.get('inngs2', {}) or t2_inngs
        
        team1_id = team1.get('imageId', 0)
        team2_id = team2.get('imageId', 0)
        
        return {
            'match_id': str(info.get('matchId', '')),
            'series_name': series_name,
            'match_desc': info.get('matchDesc', '') or '',
            'match_format': info.get('matchFormat', '') or '',
            'team1_name': team1.get('teamName', '') or '',
            'team1_short': team1.get('teamSName', '') or '',
            'team1_flag': f"https://static.cricbuzz.com/a/img/v1/24x18/i1/c{team1_id}/flag.jpg" if team1_id else '',
            'team1_score': str(t1_inngs.get('runs', '')) if t1_inngs else '',
            'team1_wickets': str(t1_inngs.get('wickets', '')) if t1_inngs else '',
            'team1_overs': str(t1_inngs.get('overs', '')) if t1_inngs else '',
            'team2_name': team2.get('teamName', '') or '',
            'team2_short': team2.get('teamSName', '') or '',
            'team2_flag': f"https://static.cricbuzz.com/a/img/v1/24x18/i1/c{team2_id}/flag.jpg" if team2_id else '',
            'team2_score': str(t2_inngs.get('runs', '')) if t2_inngs else '',
            'team2_wickets': str(t2_inngs.get('wickets', '')) if t2_inngs else '',
            'team2_overs': str(t2_inngs.get('overs', '')) if t2_inngs else '',
            'status': CricbuzzAPI._get_status(info.get('state', '')),
            'state': info.get('state', '') or '',
            'status_text': info.get('status', '') or '',
            'venue': (info.get('venueInfo', {}) or {}).get('ground', '') or '',
            'start_time': int(info.get('startDate', 0) or 0),
        }
    
    @staticmethod
    def _get_status(state):
        """Convert state to our status enum"""
        state = (state or '').lower()
        if any(x in state for x in ['live', 'inprogress', 'in progress', 'stump', 'lunch', 'tea', 'innings break', 'drinks']):
            return 'live'
        elif any(x in state for x in ['complete', 'ended', 'abandon', 'cancel', 'delay']):
            return 'completed'
        elif any(x in state for x in ['preview', 'upcoming', 'scheduled']):
            return 'upcoming'
        return 'upcoming'

"""
Cricbuzz Cricket API (RapidAPI) - REAL-TIME LIVE SCORES
Uses the official Cricbuzz data source via apidojo
"""
import requests
import logging
import time
import random
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

BASE_URL = "https://cricbuzz-cricket.p.rapidapi.com"
API_HOST = "cricbuzz-cricket.p.rapidapi.com"


class CricbuzzAPI:
    """Cricbuzz API for real-time cricket data"""
    
    @staticmethod
    def _headers(api_key):
        return {
            "x-rapidapi-host": API_HOST,
            "x-rapidapi-key": api_key
        }
    
    @staticmethod
    def _safe_get(url, api_key, max_retries=2, timeout=15):
        for attempt in range(max_retries):
            try:
                logger.info(f"🏏 API: {url.split('/')[-1]}")
                r = requests.get(url, headers=CricbuzzAPI._headers(api_key), timeout=timeout)
                logger.info(f"🏏 Status: {r.status_code}")
                
                if r.status_code == 200:
                    try:
                        return r.json()
                    except Exception as e:
                        logger.error(f"🏏 JSON error: {e}")
                        return None
                elif r.status_code == 429:
                    logger.warning("🏏 Rate limit hit")
                    time.sleep(3)
                    continue
                elif r.status_code == 403:
                    logger.error("🏏 403 Forbidden - Check API subscription!")
                    return None
                elif r.status_code == 401:
                    logger.error("🏏 401 Unauthorized - Invalid API key!")
                    return None
                else:
                    logger.error(f"🏏 HTTP {r.status_code}: {r.text[:200]}")
                    return None
            except Exception as e:
                logger.error(f"🏏 Exception: {e}")
                if attempt < max_retries - 1:
                    time.sleep(2)
        return None
    
    @staticmethod
    def get_live_matches(api_key):
        """Get all currently LIVE matches with real-time scores"""
        if not api_key:
            return []
        url = f"{BASE_URL}/matches/v1/live"
        data = CricbuzzAPI._safe_get(url, api_key)
        return CricbuzzAPI._parse_matches_list(data) if data else []
    
    @staticmethod
    def get_upcoming_matches(api_key):
        """Get upcoming matches"""
        if not api_key:
            return []
        url = f"{BASE_URL}/matches/v1/upcoming"
        data = CricbuzzAPI._safe_get(url, api_key)
        return CricbuzzAPI._parse_matches_list(data) if data else []
    
    @staticmethod
    def get_recent_matches(api_key):
        """Get recent completed matches"""
        if not api_key:
            return []
        url = f"{BASE_URL}/matches/v1/recent"
        data = CricbuzzAPI._safe_get(url, api_key)
        return CricbuzzAPI._parse_matches_list(data) if data else []
    
    @staticmethod
    def get_current_matches(api_key):
        """Alias for live matches"""
        return CricbuzzAPI.get_live_matches(api_key)
    
    @staticmethod
    def get_matches_list(api_key, offset=0):
        """Get combined list of live + upcoming + recent"""
        live = CricbuzzAPI.get_live_matches(api_key)
        upcoming = CricbuzzAPI.get_upcoming_matches(api_key)
        recent = CricbuzzAPI.get_recent_matches(api_key)
        return live + upcoming + recent
    
    @staticmethod
    def get_match_info(api_key, match_id):
        """Get detailed match info"""
        if not api_key or not match_id:
            return None
        url = f"{BASE_URL}/mcenter/v1/{match_id}"
        return CricbuzzAPI._safe_get(url, api_key)
    
    @staticmethod
    def get_live_score(api_key, match_id):
        """Get real-time live score for a specific match"""
        if not api_key or not match_id:
            return None
        url = f"{BASE_URL}/mcenter/v1/{match_id}/scard"
        return CricbuzzAPI._safe_get(url, api_key)
    
    @staticmethod
    def _parse_matches_list(data):
        """Parse Cricbuzz matches list response"""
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
                    match_list = series_data.get('matches', []) or []
                    
                    for m in match_list:
                        try:
                            parsed = CricbuzzAPI._parse_single_match(m, series_name)
                            if parsed and parsed.get('match_id'):
                                matches.append(parsed)
                        except Exception as e:
                            logger.error(f"🏏 Single match parse error: {e}")
                            continue
        except Exception as e:
            logger.error(f"🏏 _parse_matches_list error: {e}")
        
        logger.info(f"🏏 Parsed {len(matches)} matches from Cricbuzz")
        return matches
    
    @staticmethod
    def _parse_single_match(m, series_name):
        """Parse single match with live score details"""
        try:
            info = m.get('matchInfo', {}) or {}
            score = m.get('matchScore', {}) or {}
            
            team1 = info.get('team1', {}) or {}
            team2 = info.get('team2', {}) or {}
            
            # Live scores - try both innings, use latest
            t1_score_data = score.get('team1Score', {}) or {}
            t2_score_data = score.get('team2Score', {}) or {}
            
            # Prefer inngs2 if available, else inngs1
            t1_inngs = t1_score_data.get('inngs2') or t1_score_data.get('inngs1', {}) or {}
            t2_inngs = t2_score_data.get('inngs2') or t2_score_data.get('inngs1', {}) or {}
            
            team1_id = team1.get('imageId', 0) or 0
            team2_id = team2.get('imageId', 0) or 0
            
            match_id = str(info.get('matchId', ''))
            if not match_id:
                return {}
            
            # Team names
            team1_name = team1.get('teamName', '') or ''
            team2_name = team2.get('teamName', '') or ''
            team1_short = team1.get('teamSName', '') or (team1_name[:3].upper() if team1_name else 'T1')
            team2_short = team2.get('teamSName', '') or (team2_name[:3].upper() if team2_name else 'T2')
            
            # Determine status
            state = info.get('state', '') or ''
            status_text = info.get('status', '') or ''
            state_lower = state.lower()
            status_lower = status_text.lower()
            
            # Priority-based status detection
            if any(x in state_lower for x in ['complete', 'ended', 'abandon', 'cancel']):
                status = 'completed'
            elif any(x in status_lower for x in ['won by', 'win by', 'beat by', 'drawn', 'tied']):
                status = 'completed'
            elif any(x in state_lower for x in ['preview', 'upcoming', 'scheduled']):
                status = 'upcoming'
            elif any(x in state_lower for x in ['live', 'inprogress', 'in progress', 'stump', 
                                                  'lunch', 'tea', 'innings break', 'drinks',
                                                  'rain', 'delay']):
                status = 'live'
            else:
                status = 'upcoming'
            
            return {
                'match_id': match_id,
                'series_name': series_name,
                'match_desc': info.get('matchDesc', '') or '',
                'match_format': info.get('matchFormat', '') or '',
                'team1_name': team1_name,
                'team1_short': team1_short,
                'team1_flag': f"https://static.cricbuzz.com/a/img/v1/48x48/i1/c{team1_id}/flag.jpg" if team1_id else '',
                'team1_score': str(t1_inngs.get('runs', '') if t1_inngs else ''),
                'team1_wickets': str(t1_inngs.get('wickets', '') if t1_inngs else ''),
                'team1_overs': str(t1_inngs.get('overs', '') if t1_inngs else ''),
                'team2_name': team2_name,
                'team2_short': team2_short,
                'team2_flag': f"https://static.cricbuzz.com/a/img/v1/48x48/i1/c{team2_id}/flag.jpg" if team2_id else '',
                'team2_score': str(t2_inngs.get('runs', '') if t2_inngs else ''),
                'team2_wickets': str(t2_inngs.get('wickets', '') if t2_inngs else ''),
                'team2_overs': str(t2_inngs.get('overs', '') if t2_inngs else ''),
                'status': status,
                'state': state,
                'status_text': status_text,
                'venue': (info.get('venueInfo', {}) or {}).get('ground', '') or '',
                'start_time': int(info.get('startDate', 0) or 0),
            }
        except Exception as e:
            logger.error(f"🏏 _parse_single_match error: {e}")
            return {}


class MatchSimulator:
    """Fallback simulator - generates realistic matches when API is limited"""
    
    IPL_TEAMS = [
        ('Mumbai Indians', 'MI'),
        ('Chennai Super Kings', 'CSK'),
        ('Royal Challengers Bengaluru', 'RCB'),
        ('Kolkata Knight Riders', 'KKR'),
        ('Delhi Capitals', 'DC'),
        ('Punjab Kings', 'PBKS'),
        ('Rajasthan Royals', 'RR'),
        ('Sunrisers Hyderabad', 'SRH'),
        ('Gujarat Titans', 'GT'),
        ('Lucknow Super Giants', 'LSG'),
    ]
    
    INTL_TEAMS = [
        ('India', 'IND'),
        ('Australia', 'AUS'),
        ('England', 'ENG'),
        ('Pakistan', 'PAK'),
        ('South Africa', 'SA'),
        ('New Zealand', 'NZ'),
        ('Sri Lanka', 'SL'),
        ('Bangladesh', 'BAN'),
        ('West Indies', 'WI'),
        ('Afghanistan', 'AFG'),
    ]
    
    VENUES = [
        'Wankhede Stadium, Mumbai',
        'M. A. Chidambaram Stadium, Chennai',
        'Eden Gardens, Kolkata',
        'M. Chinnaswamy Stadium, Bengaluru',
        'Narendra Modi Stadium, Ahmedabad',
        'Arun Jaitley Stadium, Delhi',
        'MCG, Melbourne',
        'Lords, London',
        'The Oval, London',
        'SCG, Sydney',
        'Wanderers, Johannesburg',
        'Dubai International Stadium',
        'Sharjah Cricket Stadium',
    ]
    
    @staticmethod
    def generate_matches(count_live=3, count_upcoming=5, count_completed=4):
        """Generate realistic match set"""
        matches = []
        now = datetime.utcnow()
        
        for i in range(count_live):
            matches.append(MatchSimulator._create_match('live', now, i))
        
        for i in range(count_upcoming):
            hours_ahead = 2 + (i * 6) + random.randint(1, 3)
            matches.append(MatchSimulator._create_match('upcoming', now + timedelta(hours=hours_ahead), i))
        
        for i in range(count_completed):
            hours_ago = 6 + (i * 12) + random.randint(1, 4)
            matches.append(MatchSimulator._create_match('completed', now - timedelta(hours=hours_ago), i))
        
        return matches
    
    @staticmethod
    def _create_match(status, match_time, index):
        """Create a single realistic match"""
        use_intl = random.random() > 0.5
        
        if use_intl:
            team_pool = MatchSimulator.INTL_TEAMS
            format_type = random.choice(['T20', 'ODI', 'TEST'])
            series_options = [
                'ICC World Cup 2025',
                'Asia Cup 2025',
                f'{format_type} International Series',
                'Champions Trophy 2025',
                f'Tri-Nation {format_type} Series',
            ]
            series = random.choice(series_options)
        else:
            team_pool = MatchSimulator.IPL_TEAMS
            format_type = 'T20'
            series = 'IPL 2025'
        
        t1, t2 = random.sample(team_pool, 2)
        team1_name, team1_short = t1[0], t1[1]
        team2_name, team2_short = t2[0], t2[1]
        
        venue = random.choice(MatchSimulator.VENUES)
        match_num = random.randint(1, 60)
        match_desc = f"{team1_short} vs {team2_short}, Match {match_num}"
        
        match_id = f"sim_{status}_{index}_{int(match_time.timestamp())}"
        
        team1_score = team1_wickets = team1_overs = ''
        team2_score = team2_wickets = team2_overs = ''
        status_text = ''
        
        if status == 'live':
            team1_score = str(random.randint(60, 180))
            team1_wickets = str(random.randint(2, 8))
            team1_overs = f"{random.randint(8, 19)}.{random.randint(0, 5)}"
            
            if random.random() > 0.5:
                team2_score = str(random.randint(30, int(team1_score)))
                team2_wickets = str(random.randint(1, 6))
                team2_overs = f"{random.randint(3, 15)}.{random.randint(0, 5)}"
                need = int(team1_score) - int(team2_score) + 1
                balls_left = max(6, (20 - int(float(team2_overs))) * 6)
                status_text = f"{team2_name} need {need} runs in {balls_left} balls"
            else:
                status_text = f"{team1_name} batting"
        
        elif status == 'completed':
            team1_score = str(random.randint(120, 220))
            team1_wickets = str(random.randint(4, 10))
            team1_overs = "20.0" if format_type == 'T20' else "50.0"
            team2_score = str(random.randint(80, 240))
            team2_wickets = str(random.randint(6, 10))
            team2_overs = f"{random.randint(15, 20)}.{random.randint(0, 5)}"
            
            if int(team1_score) > int(team2_score):
                margin = int(team1_score) - int(team2_score)
                status_text = f"{team1_name} won by {margin} runs"
            else:
                wkts_left = 10 - int(team2_wickets)
                status_text = f"{team2_name} won by {wkts_left} wickets"
        
        else:
            time_str = match_time.strftime('%d %b, %I:%M %p GMT')
            status_text = f"Match starts at {time_str}"
        
        return {
            'match_id': match_id,
            'series_name': series,
            'match_desc': match_desc,
            'match_format': format_type,
            'team1_name': team1_name,
            'team1_short': team1_short,
            'team1_flag': '',
            'team1_score': team1_score,
            'team1_wickets': team1_wickets,
            'team1_overs': team1_overs,
            'team2_name': team2_name,
            'team2_short': team2_short,
            'team2_flag': '',
            'team2_score': team2_score,
            'team2_wickets': team2_wickets,
            'team2_overs': team2_overs,
            'status': status,
            'state': 'Live' if status == 'live' else ('Complete' if status == 'completed' else 'Preview'),
            'status_text': status_text,
            'venue': venue,
            'start_time': int(match_time.timestamp() * 1000),
        }

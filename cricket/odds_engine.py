"""
Smart Odds Engine
Calculates odds with GUARANTEED house profit through manipulation
Similar strategy to color_game's calculate_winning_color_smart()
"""
import logging
import random

logger = logging.getLogger(__name__)


class OddsEngine:
    
    @staticmethod
    def get_match_winner_odds(match_data, exposure_data, house_margin=12):
        """
        Calculate Team1 / Team2 win odds
        House margin baked in + auto-rebalancing based on exposure
        """
        try:
            # Base 50/50 probability
            base_prob_t1 = 0.50
            base_prob_t2 = 0.50
            
            # Adjust based on live score
            try:
                t1_score = int(str(match_data.get('team1_score', '') or '0').strip() or 0)
                t2_score = int(str(match_data.get('team2_score', '') or '0').strip() or 0)
                t1_wickets = int(str(match_data.get('team1_wickets', '') or '0').strip() or 0)
                t2_wickets = int(str(match_data.get('team2_wickets', '') or '0').strip() or 0)
                
                if t1_score > 0 or t2_score > 0:
                    total = max(1, t1_score + t2_score)
                    base_prob_t1 = 0.4 + (t1_score / total) * 0.4 - (t1_wickets * 0.02)
                    base_prob_t1 = max(0.15, min(0.85, base_prob_t1))
                    base_prob_t2 = 1 - base_prob_t1
            except Exception:
                pass
            
            # Fair odds (before margin)
            fair_odds_t1 = 1 / base_prob_t1
            fair_odds_t2 = 1 / base_prob_t2
            
            # Apply house margin
            margin_factor = 1 - (house_margin / 100)
            odds_t1 = round(fair_odds_t1 * margin_factor, 2)
            odds_t2 = round(fair_odds_t2 * margin_factor, 2)
            
            # ═══ EXPOSURE REBALANCING (Manipulation Layer) ═══
            t1_exp = exposure_data.get('team1', {}).get('exposure', 0)
            t2_exp = exposure_data.get('team2', {}).get('exposure', 0)
            
            total_exp = t1_exp + t2_exp
            if total_exp > 5000:
                if t1_exp > t2_exp * 2:
                    # Too much on Team 1 → make Team 2 attractive
                    odds_t1 = round(odds_t1 * 0.85, 2)
                    odds_t2 = round(odds_t2 * 1.15, 2)
                elif t2_exp > t1_exp * 2:
                    odds_t2 = round(odds_t2 * 0.85, 2)
                    odds_t1 = round(odds_t1 * 1.15, 2)
            
            # Enforce min/max odds
            odds_t1 = max(1.30, min(15.00, odds_t1))
            odds_t2 = max(1.30, min(15.00, odds_t2))
            
            return {
                'team1': odds_t1,
                'team2': odds_t2,
                'margin_applied': house_margin,
            }
        except Exception as e:
            logger.error(f"get_match_winner_odds error: {e}")
            return {'team1': 1.85, 'team2': 1.85, 'margin_applied': house_margin}
    
    @staticmethod
    def get_toss_winner_odds(exposure_data=None, house_margin=15):
        """Toss - 50/50 with margin"""
        try:
            margin_factor = 1 - (house_margin / 100)
            base = round(2.0 * margin_factor, 2)
            
            odds_t1 = base
            odds_t2 = base
            
            # Rebalance on exposure
            if exposure_data:
                t1_exp = exposure_data.get('team1', {}).get('exposure', 0)
                t2_exp = exposure_data.get('team2', {}).get('exposure', 0)
                total = t1_exp + t2_exp
                if total > 3000:
                    if t1_exp > t2_exp * 2:
                        odds_t1 = round(odds_t1 * 0.90, 2)
                        odds_t2 = round(odds_t2 * 1.10, 2)
                    elif t2_exp > t1_exp * 2:
                        odds_t2 = round(odds_t2 * 0.90, 2)
                        odds_t1 = round(odds_t1 * 1.10, 2)
            
            return {
                'team1': max(1.30, min(15.00, odds_t1)),
                'team2': max(1.30, min(15.00, odds_t2)),
                'margin_applied': house_margin,
            }
        except Exception:
            return {'team1': 1.70, 'team2': 1.70, 'margin_applied': house_margin}
    
    @staticmethod
    def apply_user_adjustments(base_odds, user_stats, new_user_boost=True, vip_penalty=True):
        """
        Silent per-user odds adjustment (like color game new-user boost)
        - New users get 5% better odds (hook them)
        - Big winners get 8% worse odds (protect house)
        """
        try:
            total_bets = int(user_stats.get('total_bets') or 0)
            total_won = float(user_stats.get('total_won') or 0)
            total_wagered = float(user_stats.get('total_wagered') or 0)
            
            # New user boost
            if new_user_boost and total_bets < 3:
                return round(base_odds * 1.05, 2)
            
            # VIP penalty for big winners
            if vip_penalty and total_wagered > 0:
                if total_won > total_wagered * 1.5 and total_bets > 10:
                    return round(base_odds * 0.92, 2)
            
            return base_odds
        except Exception:
            return base_odds
    
    @staticmethod
    def check_exposure_limit(current_exposure, new_bet_potential, max_exposure=100000):
        """Check if accepting this bet exceeds exposure limit"""
        try:
            new_exposure = current_exposure + new_bet_potential
            return new_exposure <= max_exposure, new_exposure
        except Exception:
            return True, 0

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from video_studio import director


class AutonomousReviewTest(TestCase):
    def test_asset_case_survives_restart_and_validates_the_target(self):
        case=dict(episode="ep",index=0,sample=12,identity="letter",look=None,reason="信封印章模糊")
        letter=dict(candidate="letter",kind="props",name="信封",parent=None)
        agent=dict(events=[],issues=[case],assets=[letter],appearances=[
            dict(episode="ep",index=0,sample=12,identity="letter",look=None,uncertain=True)])
        run=dict(agent=agent,episodes=[dict(id="ep",position=1,clips=[dict(start=0,frames=50)])])
        saved=[]
        manager=SimpleNamespace(save=lambda r:saved.append(json.dumps(r)))
        def decision(target):
            return director.AssetDecision(action="match",target=target,box=[0,0,.3,.4],
                reason="可见红色印章",next_frame=30,look_name="")
        with TemporaryDirectory() as temp, patch.object(director.visual_inventory,"prepare_frames"), patch.object(director,"source_crop"),patch.object(director.storyboard,"ref_sheet"):
            with patch.object(director,"ask",side_effect=[decision("unknown"),RuntimeError("interrupted")]):
                with self.assertRaises(RuntimeError):
                    director.investigate_assets(manager,run,Path(temp),None)
            recovered=json.loads(saved[-1])
            case=recovered["agent"]["issues"][0]
            self.assertFalse(case.get("resolved"))
            self.assertEqual([a["action"] for a in case["attempts"]],["invalid","started"])
            with patch.object(director,"ask",return_value=decision("letter")) as ask:
                director.investigate_assets(manager,recovered,Path(temp),None)
                director.investigate_assets(manager,recovered,Path(temp),None)
                self.assertEqual(ask.call_count,1)
            self.assertTrue(case["resolved"])
            self.assertEqual(case["attempts"][-1]["number"],3)
            obs=recovered["agent"]["appearances"]
            self.assertTrue(obs[0]["ignored"])
            self.assertEqual((obs[-1]["identity"],obs[-1]["uncertain"]),("letter",False))

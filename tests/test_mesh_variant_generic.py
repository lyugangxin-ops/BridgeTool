import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from models.mesh_variant import source_text, refined_text, create_verified_variant
from models.mesh_variant_generic import (plan, GenericAudit, compare, read_audit,
    support_probe, candidate_support_indices)

ROOT = Path(__file__).resolve().parents[1]
MODEL = """FINISH
/CLEAR,NOSTART
/PREP7
CSYS,0
ET,1,BEAM188
ET,2,MASS21
K,1,0,0,0
K,2,1,0,0
L,1,2
ALLSEL,ALL
LESIZE,ALL,,,1
LMESH,ALL
NSEL,S,LOC,X,0
NSEL,R,LOC,Y,0
NSEL,R,LOC,Z,0
TYPE,2
E,1
D,ALL,UZ,0
ALLSEL,ALL
FINISH
"""


class GenericVariantTests(unittest.TestCase):
    def test_examples(self):
        files = sorted((ROOT/'examples').glob('*.apdl')) + sorted(ROOT.glob('Testbruecke*.apdl'))
        self.assertEqual(len(files), 8)
        for file in files:
            with self.subTest(file=file.name):
                s = source_text(file)
                p = plan(s)
                self.assertGreater(p.beams, 0)
                for d in (2,3,4):
                    c = refined_text(s,d)
                    self.assertIn(f"LESIZE,ALL,,,{d}", c)
                    self.assertEqual(len(c.splitlines()),len(s.splitlines()))
                    self.assertNotIn("SOLVE\n", c)

    def test_mass_and_support(self):
        p = plan(MODEL)
        c = refined_text(MODEL, 3)
        self.assertEqual(p.beams,1)
        self.assertEqual(len(p.mass_lines),1)
        self.assertIn("E,bt_mn", c)
        self.assertNotIn("\nE,1\n", c)
        probe = support_probe(c,candidate_support_indices(p))
        self.assertIn("*CFCLOS\nD,ALL,UZ,0",probe)
        base=GenericAudit(1,2,((1,1,0.,0.,0.),),((1,0.,0.,0.),))
        new=GenericAudit(3,4,base.masses,base.supports)
        compare(base,new,p,3)
        for bad in (GenericAudit(2,4,base.masses,base.supports),
                    GenericAudit(3,4,(),base.supports),
                    GenericAudit(3,4,base.masses,((1,1.,0.,0.),))):
            with self.assertRaises(ValueError):
                compare(base,bad,p,3)

    def test_reject_unsafe(self):
        for bad in (MODEL.replace("D,ALL,UZ,0","D,1,UZ,0"),
                    MODEL.replace("NSEL,R,LOC,Z,0\n",""),
                    MODEL.replace("LESIZE,ALL,,,1","LESIZE,1,,,1"),
                    MODEL.replace("LMESH,ALL","LMESH,ALL $ SOLVE"),
                    MODEL.replace("FINISH\n","/INPUT,external,apdl\n",1)):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    plan(bad)

    def test_export_validation_and_failed_audit_not_published(self):
        p=plan(MODEL)
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            (folder/'mesh_audit.csv').write_text('1,2,1\n1,1,0,0,0\n')
            (folder/'mesh_support.csv').write_text('1,1,0,0,0\n')
            self.assertEqual(read_audit(folder,p).beams,1)
            (folder/'mesh_support.csv').write_text('1,2,0,0,0\n')
            with self.assertRaises(ValueError):
                read_audit(folder,p)
            src=folder/'source.apdl';src.write_text(MODEL)
            with patch('models.mesh_variant.generic.run_audit',side_effect=ValueError("test")):
                with self.assertRaises(RuntimeError):
                    create_verified_variant(src,2,folder)
            self.assertEqual(src.read_text(),MODEL)
            self.assertFalse(list(folder.glob('Netz_*/netzvariante.apdl')))

    def test_verified_candidate_uses_own_folder(self):
        p=plan(MODEL)
        base=GenericAudit(1,2,((1,1,0.,0.,0.),),((1,0.,0.,0.),))
        new=GenericAudit(2,3,base.masses,base.supports)
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp);src=folder/'source.apdl';src.write_text(MODEL)
            with patch('models.mesh_variant.generic.run_audit',side_effect=[base,new]):
                target,_,_=create_verified_variant(src,2,folder)
            self.assertTrue(target.is_file())
            self.assertNotEqual(target.parent,src.parent)
            self.assertIn('LESIZE,ALL,,,2',target.read_text())
            self.assertEqual(src.read_text(),MODEL)

    def test_already_refined_uniform_model(self):
        raw = MODEL.replace("LESIZE,ALL,,,1", "LESIZE,ALL,,,4")
        p = plan(raw)
        self.assertEqual(p.base_divisions,4)
        self.assertIn("LESIZE,ALL,,,8",refined_text(raw,8))
        for bad in (1,4,65):
            with self.assertRaises(ValueError):
                refined_text(raw,bad)

    def test_verified_variant_can_refine_again(self):
        from models.mesh_variant import describe_mesh_source
        base = GenericAudit(1,2,((1,1,0.,0.,0.),),((1,0.,0.,0.),))
        four = GenericAudit(4,5,base.masses,base.supports)
        eight = GenericAudit(8,9,base.masses,base.supports)
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp);src=folder/'source.apdl';src.write_text(MODEL)
            with patch('models.mesh_variant.generic.run_audit',side_effect=[base,four]):
                first,_,_=create_verified_variant(src,4,folder)
            self.assertEqual(describe_mesh_source(first).divisions,4)
            self.assertEqual(describe_mesh_source(first).beams,4)
            with patch('models.mesh_variant.generic.run_audit',side_effect=[four,eight]) as audit:
                second,_,_=create_verified_variant(first,8,folder)
            self.assertTrue(audit.call_args_list[0].kwargs["candidate"])
            self.assertIn("LESIZE,ALL,,,4",first.read_text())
            self.assertIn("LESIZE,ALL,,,8",second.read_text())
            self.assertEqual(describe_mesh_source(second).divisions,8)
            self.assertNotEqual(first.parent,second.parent)
            self.assertEqual(src.read_text(),MODEL)
            (second.parent/'original_snapshot.apdl').write_text(MODEL+"! edited\n")
            with self.assertRaises(ValueError):
                describe_mesh_source(second)

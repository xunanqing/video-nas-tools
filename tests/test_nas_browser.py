import unittest
from unittest.mock import patch
from app import nas_browser as nas
class NasTests(unittest.TestCase):
 def test_server_and_share_navigation(self):
  with patch.object(nas,'shares',return_value=['photos','media']):
   result=nas.folders(r'\\192.168.101.31');self.assertFalse(result['selectable']);self.assertIsNone(result['parent']);self.assertEqual(result['folders'][0]['path'],r'\\192.168.101.31\photos')
  with patch.object(nas.os,'scandir') as scan:
   scan.return_value.__enter__.return_value=[]
   result=nas.folders(r'\\192.168.101.31',r'\\192.168.101.31\photos');self.assertEqual(result['parent'],r'\\192.168.101.31');self.assertTrue(result['selectable'])
 def test_reject_escape_and_local_path(self):
  for path in [r'C:\photos',r'\\other\photos',r'\\192.168.101.31\..\photos']:
   with self.assertRaises(ValueError):nas.folders(r'\\192.168.101.31',path)
 def test_entry_normalizes_trailing_separator(self):
  self.assertEqual(nas.normalize('//192.168.101.31/photos/'),r'\\192.168.101.31\photos')
if __name__=='__main__':unittest.main()

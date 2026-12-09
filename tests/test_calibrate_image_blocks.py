import unittest
from calibrate_image_blocks import excluded


class CalibrationScopeTests(unittest.TestCase):
    def test_excluded_group_heads_and_renames_not_unrelated_prefixes(self):
        for name in ['IMG_5912.HEIC','img_5912_00001.jpg','IMG_5626_00001.heic']:
            self.assertTrue(excluded({'first':name,'paths':['unrelated.jpg']}))
        self.assertTrue(excluded({'first':'renamed.jpg','name':'IMG_5912'}))
        self.assertFalse(excluded({'first':'IMG_59120.jpg'}))
        self.assertFalse(excluded({'first':'other.jpg','paths':['IMG_5912.HEIC']}))


if __name__=='__main__':unittest.main()

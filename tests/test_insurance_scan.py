from decimal import Decimal
import unittest
from dhan_visual.fyers_readonly import parse_insurance_chain

def chain(*rows):
    return {"data":{"optionsChain":[{"symbol":"NSE:TEST-EQ","option_type":"","strike_price":-1,"ltp":100},*rows]}}

def option(strike,kind,ltp):
    return {"symbol":f"NSE:TEST26DEC{strike}{kind}","option_type":kind,"strike_price":strike,"ltp":ltp}

class InsuranceTests(unittest.TestCase):
    def test_atm_put_without_call(self):
        result=parse_insurance_chain(chain(option(100,"PE",3),option(105,"PE",8)),"TEST","DEC-26")
        self.assertEqual(result.strike,Decimal("100"))
        self.assertEqual(result.premium_pct,Decimal("3"))
    def test_nearest_missing_put_not_replaced(self):
        self.assertIsNone(parse_insurance_chain(chain(option(100,"CE",3),option(105,"PE",8)),"TEST","DEC-26"))
    def test_duplicate_put_and_wrong_expiry(self):
        self.assertIsNone(parse_insurance_chain(chain(option(100,"PE",3),option(100,"PE",4)),"TEST","DEC-26"))
        self.assertIsNone(parse_insurance_chain(chain(option(100,"PE",3)),"TEST","JAN-27"))

if __name__=="__main__":
    unittest.main()

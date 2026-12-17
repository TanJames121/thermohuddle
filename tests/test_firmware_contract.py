import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from pipeline.esp32_sensor_bridge import parse_esp32_line


class FirmwareContract(unittest.TestCase):
    def test_unknown_gas_is_not_zero(self):
        packet = dict(status='degraded', floor_c={'A':39}, fan_on=False,
                      mq137_raw=123, mq137_volts=.25, mq137_do_alert=False,
                      nh3_rel_ppm=None, p0_tripped=True)
        data = parse_esp32_line(json.dumps(packet), now=10)
        self.assertIsNone(data['nh3_rel_ppm'])
        self.assertTrue(data['p0_tripped'])
        self.assertEqual(data['floor_c']['A'],39)

    @unittest.skipUnless(shutil.which('g++'), 'needs C++ compiler')
    def test_native_gas_conversion(self):
        src = '''#include "mq137.h"
#include <cassert>
int main(){
 assert(!isfinite(relativeNH3(1,0,0,0)));
 assert(!isfinite(relativeNH3(2.5,1,1,0.5)));
 assert(!isfinite(relativeNH3(0,1,1,0.5)));
 assert(fabs(relativeNH3(1.25,10,10,0.5)-34.67)<0.001);
}'''
        folder = Path(__file__).resolve().parents[1]/'firmware/ThermohaddleDht22Mq_nov13a'
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp)/'check'
            subprocess.run(['g++','-std=c++11','-I',str(folder),'-x','c++','-','-o',str(exe)],input=src,text=True,check=True)
            subprocess.run([str(exe)],check=True)

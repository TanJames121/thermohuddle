"""Pinned YOLO11n exports. Factory keeps legacy ChickenVision preprocessing."""
import hashlib
from pathlib import Path

import numpy as np

PT = 'b5325a0bc09858853b55b8d7f991fce7c8b2c04ab756518c82d7c052038b52d5'
ONNX = '009da90b9b796c2e284ecf90510c5e63c5e3fd8c438d0e7e6fa4b2d501d5f363'
BIN = '4ed70ce28203f168257e8ad6838798e41cfe8a98b42379246e6b4219b7b0b611'
PARAM = 'c70298696b4ce8842ed0e3ed101db4e18f680a114e90d8de4c3ccedcde5f9186'
META = '728903076b62c9de125860a280646fa54a15a75d4cd01928cc0e83d517397cdb'


def load(directory, backend='onnx', image_size=640, confidence=.40, **options):
    from chicken_vision import ChickenVision
    file, sha = {'pt': ('best.pt', PT), 'onnx': ('best.onnx', ONNX),
                 'ncnn': ('best_ncnn_model/model.ncnn.bin', BIN)}[backend]
    return ChickenVision(Path(directory).expanduser()/file, confidence=confidence,
                         single_class=True, image_size=image_size, expected_sha256=sha, **options)


class Export:
    names = {0:'chick'}

    def __init__(self, path, digest, size):
        if size != 640:
            raise ValueError('fixed 640 export; use PT for other sizes')
        self.onnx = path.suffix == '.onnx'
        if self.onnx:
            import onnxruntime as ort
            if digest != ONNX:
                raise ValueError('unknown vision export')
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            opts.inter_op_num_threads = 1
            self.net = ort.InferenceSession(path.read_bytes(), opts, providers=['CPUExecutionProvider'])
            inp, = self.net.get_inputs()
            out, = self.net.get_outputs()
            if (inp.name != 'images' or inp.shape != [1,3,640,640] or out.name != 'output0'
                    or out.shape != [1,5,8400] or self.net.get_modelmeta().custom_metadata_map['names'] != "{0: 'chick'}"):
                raise ValueError('incorrect YOLO signature')
        else:
            import ncnn
            self.ncnn = ncnn
            param = path.with_suffix('.param')
            if (digest != BIN or hashlib.sha256(param.read_bytes()).hexdigest() != PARAM
                    or hashlib.sha256((path.parent/'metadata.yaml').read_bytes()).hexdigest() != META):
                raise ValueError('NCNN bundle mismatch')
            self.net = ncnn.Net()
            self.net.opt.num_threads = 2
            self.net.opt.use_vulkan_compute = False
            if self.net.load_param(str(param)) or self.net.load_model(str(path)):
                raise ValueError('NCNN load failure')

    def detect(self, frame, conf, iou):
        import cv2
        h, w = frame.shape[:2]
        scale = 640 / max(h,w)
        nw, nh = max(1,round(w*scale)), max(1,round(h*scale))
        x, y = (640-nw)//2, (640-nh)//2
        canvas = np.full((640,640,3), 114, np.uint8)
        canvas[y:y+nh,x:x+nw] = cv2.resize(frame,(nw,nh))
        rgb = np.ascontiguousarray(canvas[:,:,::-1].transpose(2,0,1), dtype=np.float32)/255
        if self.onnx:
            raw = self.net.run(['output0'], {'images':rgb[None]})[0][0]
        else:
            ex = self.net.create_extractor()
            tensor = self.ncnn.Mat(rgb)
            if ex.input('in0', tensor):
                raise ValueError('NCNN input')
            rc, mat = ex.extract('out0')
            if rc:
                raise ValueError('NCNN output')
            raw = np.asarray(mat)
        if raw.shape != (5,8400) or not np.isfinite(raw).all():
            raise ValueError('invalid detections')
        p = raw.T[raw[4] >= min(conf,.05)]
        if not len(p):
            return [], []
        boxes = p[:,:4].copy()
        boxes[:,:2] -= boxes[:,2:]/2
        scores = p[:,4].tolist()
        keep = cv2.dnn.NMSBoxes(boxes.tolist(), scores, 0., iou)
        boxes[:,2:] += boxes[:,:2]
        boxes[:,::2] = np.clip((boxes[:,::2]-x)/scale,0,w)
        boxes[:,1::2] = np.clip((boxes[:,1::2]-y)/scale,0,h)
        return [boxes[i].tolist()+[scores[i],0] for i in keep if scores[i]>=conf][:1000], scores

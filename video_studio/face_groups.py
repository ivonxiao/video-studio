from pathlib import Path
from uuid import uuid4

import cv2
import numpy as np


def group_frames(frames):
    models=Path(__file__).parent / "models"
    detector=cv2.FaceDetectorYN.create(str(models/"face_detection_yunet_2023mar.onnx"),"", (640,640),0.82)
    encoder=cv2.FaceRecognizerSF.create(str(models/"face_recognition_sface_2021dec.onnx"),"")
    clusters=[]
    for frame in frames:
        image=cv2.imread(frame["path"])
        if image is None:
            continue
        height,width=image.shape[:2]
        detector.setInputSize((width,height))
        _,faces=detector.detect(image)
        assigned=set()
        for face in sorted(faces if faces is not None else [],key=lambda f:-f[-1]):
            x,y,w,h=face[:4]
            if min(w,h)<24:
                continue
            aligned=encoder.alignCrop(image,face)
            vector=encoder.feature(aligned).reshape(-1)
            vector/=max(np.linalg.norm(vector),1e-9)
            scores=[float(vector@c["centroid"]) if i not in assigned else -1. for i,c in enumerate(clusters)]
            i=int(np.argmax(scores)) if scores else -1
            # Use a conservative match and never merge people co-occurring in one frame.
            if i<0 or scores[i]<0.41:
                i=len(clusters)
                clusters.append({"sum":np.zeros_like(vector),"centroid":vector,"quality":-1.,
                    "item":{"id":str(uuid4()),"kind":"characters","count":0,"appearances":[]}})
            assigned.add(i)
            c=clusters[i]
            c["sum"]+=vector
            c["centroid"]=c["sum"]/np.linalg.norm(c["sum"])
            item=c["item"]
            item["count"]+=1
            item["appearances"].append([frame["episode"],frame["index"]])
            quality=float(face[-1])*min(w,h)
            if quality>c["quality"]:
                left,top=max(0.,x-.35*w),max(0.,y-.45*h)
                right,bottom=min(width,x+1.35*w),min(height,y+1.45*h)
                item.update(episode=frame["episode"],index=frame["index"],
                            rect=[float(left/width),float(top/height),float((right-left)/width),float((bottom-top)/height)])
                c["quality"]=quality
    return sorted((c["item"] for c in clusters),key=lambda i:-i["count"])

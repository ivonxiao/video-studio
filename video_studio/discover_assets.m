#import <Foundation/Foundation.h>
#import <Vision/Vision.h>
#import <ImageIO/ImageIO.h>

static CGRect pixels(CGRect b, CGFloat w, CGFloat h) {
    return CGRectMake(b.origin.x*w,(1-CGRectGetMaxY(b))*h,b.size.width*w,b.size.height*h);
}

// Feature prints group visually similar crops; a group is a suggestion for the editor.
static void add(NSMutableDictionary *groups, NSString *kind, CGRect rect, CGImageRef image, NSDictionary *frame) {
    CGFloat w=CGImageGetWidth(image), h=CGImageGetHeight(image);
    rect=CGRectIntersection(CGRectIntegral(rect),CGRectMake(0,0,w,h));
    if(rect.size.width<16 || rect.size.height<16) return;
    CGImageRef crop=CGImageCreateWithImageInRect(image,rect);
    if(!crop) return;
    VNGenerateImageFeaturePrintRequest *request=[VNGenerateImageFeaturePrintRequest new];
    if(@available(macOS 14.0,*)) request.revision=VNGenerateImageFeaturePrintRequestRevision2;
    VNImageRequestHandler *handler=[[VNImageRequestHandler alloc] initWithCGImage:crop options:@{}];
    BOOL ok=[handler performRequests:@[request] error:NULL];
    CGImageRelease(crop);
    VNFeaturePrintObservation *fp=request.results.firstObject;
    if(!ok || !fp) return;
    NSMutableArray *items=groups[kind];
    float best=[kind isEqualToString:@"characters"] ? 0.35 : 0.73;
    NSMutableDictionary *nearest=nil;
    for(NSMutableDictionary *item in items) {
        float dist;
        if([fp computeDistance:&dist toFeaturePrintObservation:item[@"fp"] error:NULL] && dist<best) {
            nearest=item; best=dist;
        }
    }
    if(nearest) { nearest[@"count"]=@([nearest[@"count"] intValue]+1); return; }
    [items addObject:[@{@"kind":kind,@"id":[NSUUID UUID].UUIDString.lowercaseString,@"count":@1,
      @"fp":fp,@"episode":frame[@"episode"],@"index":frame[@"index"],
      @"rect":@[@(rect.origin.x/w),@(rect.origin.y/h),@(rect.size.width/w),@(rect.size.height/h)]} mutableCopy]];
}

int main(void) { @autoreleasepool {
    NSData *input=[NSFileHandle.fileHandleWithStandardInput readDataToEndOfFile];
    NSArray *frames=[NSJSONSerialization JSONObjectWithData:input options:0 error:NULL];
    NSArray *kinds=@[@"characters",@"settings",@"props"];
    NSMutableDictionary *groups=[NSMutableDictionary new];
    for(NSString *kind in kinds) groups[kind]=[NSMutableArray new];
    for(NSDictionary *frame in frames) { @autoreleasepool {
        NSURL *url=[NSURL fileURLWithPath:frame[@"path"]];
        CGImageSourceRef src=CGImageSourceCreateWithURL((__bridge CFURLRef)url,NULL);
        if(!src) continue;
        CGImageRef image=CGImageSourceCreateImageAtIndex(src,0,NULL); CFRelease(src);
        if(!image) continue;
        CGFloat w=CGImageGetWidth(image), h=CGImageGetHeight(image);
        add(groups,@"settings",CGRectMake(0,0,w,h),image,frame);
        VNImageRequestHandler *handler=[[VNImageRequestHandler alloc] initWithCGImage:image options:@{}];
        VNDetectFaceRectanglesRequest *faces=[VNDetectFaceRectanglesRequest new];
        [handler performRequests:@[faces] error:NULL];
        for(VNFaceObservation *face in faces.results) {
            CGRect r=pixels(face.boundingBox,w,h);
            add(groups,@"characters",CGRectInset(r,-0.35*r.size.width,-0.45*r.size.height),image,frame);
        }
        VNGenerateObjectnessBasedSaliencyImageRequest *sal=[VNGenerateObjectnessBasedSaliencyImageRequest new];
        [handler performRequests:@[sal] error:NULL];
        for(VNRectangleObservation *obj in ((VNSaliencyImageObservation*)sal.results.firstObject).salientObjects) {
            CGRect r=pixels(obj.boundingBox,w,h);
            if(r.size.width*r.size.height>w*h*0.36) continue;
            BOOL facePresent=NO;
            for(VNFaceObservation *face in faces.results)
                if(CGRectIntersectsRect(r,pixels(face.boundingBox,w,h))) {facePresent=YES;break;}
            if(!facePresent) add(groups,@"props",r,image,frame);
        }
        CGImageRelease(image);
    }}
    NSMutableArray *result=[NSMutableArray new];
    for(NSString *kind in kinds) {
        [groups[kind] sortUsingDescriptors:@[[NSSortDescriptor sortDescriptorWithKey:@"count" ascending:NO]]];
        for(NSMutableDictionary *item in groups[kind]) { [item removeObjectForKey:@"fp"]; [result addObject:item]; }
    }
    NSData *data=[NSJSONSerialization dataWithJSONObject:result options:0 error:NULL];
    [NSFileHandle.fileHandleWithStandardOutput writeData:data];
    return 0;
}}

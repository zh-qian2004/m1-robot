"""Display one generated image through the vendor NV12 path, then restore LCD."""
import sys,time,signal,json,urllib.request,subprocess,os
import rclpy
from rclpy.signals import SignalHandlerOptions
from sensor_msgs.msg import Image as RosImage
from std_msgs.msg import Int32
from std_srvs.srv import Trigger

stopped=False
last_index=None
def stop(*_):
    global stopped
    stopped=True
def observed(msg):
    global last_index,stopped
    last_index=msg.data
    if msg.data in {53,54,56,57,60,61,63,64}:stopped=True
def current_index():
    try:
        with urllib.request.urlopen('http://127.0.0.1:8092/api/expression',timeout=1) as response:data=json.load(response)
        return int(data.get('system_expression') if data.get('system_expression') is not None else data.get('requested_index',0) or 0)
    except Exception:return last_index if last_index is not None else 0
def call(node,client):
    if not client.wait_for_service(timeout_sec=3):raise RuntimeError('LCD mode service unavailable')
    future=client.call_async(Trigger.Request())
    rclpy.spin_until_future_complete(node,future,timeout_sec=3)
    if not future.done() or future.result() is None or not future.result().success:raise RuntimeError('LCD mode switch failed')

def main():
    print('display: converting image',file=sys.stderr,flush=True)
    seconds=int(sys.argv[2]);assert 5<=seconds<=120
    env=dict(os.environ)
    env.pop('LD_LIBRARY_PATH',None)
    env.pop('LD_PRELOAD',None)
    # The panel is mounted clockwise: fit the upright 296x240 view first,
    # then rotate 90 degrees counterclockwise into the native 240x296 buffer.
    frame=subprocess.run(['ffmpeg','-v','error','-i',sys.argv[1],'-vf','scale=296:240:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=296:240:(ow-iw)/2:(oh-ih)/2,transpose=cclock','-frames:v','1','-pix_fmt','nv12','-f','rawvideo','pipe:1'],capture_output=True,check=True,env=env,timeout=10).stdout
    if len(frame)!=240*296*3//2:raise RuntimeError('Invalid converted NV12 frame size')
    print('display: initializing ROS',file=sys.stderr,flush=True)
    rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    node=rclpy.create_node('m1_generated_image_display')
    publisher=node.create_publisher(RosImage,'/lcd/video/nv12',1)
    other_video=[False]
    def video_frame(message):
        if message.header.frame_id!='m1_generated_image':
            other_video[0]=True
            stop()
    video_subscription=node.create_subscription(RosImage,'/lcd/video/nv12',video_frame,1)
    emoji=node.create_publisher(Int32,'/emoji/index',10)
    subscription=node.create_subscription(Int32,'/emoji/index',observed,10)
    enable=node.create_client(Trigger,'/lcd_enable');disable=node.create_client(Trigger,'/lcd_disable')
    entered=False
    try:
        print('display: waiting for LCD',file=sys.stderr,flush=True)
        deadline=time.monotonic()+3
        while publisher.get_subscription_count()==0 and time.monotonic()<deadline:rclpy.spin_once(node,timeout_sec=.1)
        if publisher.get_subscription_count()==0:raise RuntimeError('LCD image subscriber unavailable')
        if node.count_publishers('/lcd/video/nv12')>1:
            deadline=time.monotonic()+1
            while time.monotonic()<deadline and not other_video[0]:rclpy.spin_once(node,timeout_sec=.1)
            if other_video[0]:raise RuntimeError('LCD is in use by an active video stream')
        with urllib.request.urlopen('http://127.0.0.1:8092/api/expression',timeout=2) as response:status=json.load(response)
        if status.get('vendor_override'):raise RuntimeError('LCD currently owned by vendor status')
        print('display: switching LCD mode',file=sys.stderr,flush=True)
        call(node,disable);entered=True
        msg=RosImage();msg.width=240;msg.height=296;msg.encoding='nv12';msg.step=240;msg.data=frame;msg.header.frame_id='m1_generated_image'
        until=time.monotonic()+seconds;announced=False
        while not stopped and time.monotonic()<until:
            msg.header.stamp=node.get_clock().now().to_msg();publisher.publish(msg)
            if not announced:print('DISPLAY_SUBMITTED',flush=True);announced=True
            rclpy.spin_once(node,timeout_sec=0)
            time.sleep(.5)
    finally:
        if entered:
            index=current_index()
            call(node,enable)
            message=Int32();message.data=index;emoji.publish(message)
            rclpy.spin_once(node,timeout_sec=.1)
            print('DISPLAY_RESTORED',flush=True)
        node.destroy_node();rclpy.shutdown()

if __name__=='__main__':main()

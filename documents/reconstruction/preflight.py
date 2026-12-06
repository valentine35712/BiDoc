"""Bounded dependency import check, outside the web/launcher address space."""
import resource
import signal


def main():
    signal.signal(signal.SIGALRM,signal.SIG_DFL)
    signal.alarm(10)
    resource.setrlimit(resource.RLIMIT_AS,(1024**3,1024**3))
    resource.setrlimit(resource.RLIMIT_CPU,(10,10))
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    import cv2
    import img2table
    import reportlab
    from PIL import ImageFont


if __name__=='__main__':main()

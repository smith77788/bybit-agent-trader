def launch():
    from .startup_storage import recover_paper_storage
    recover_paper_storage()
    from .bot import main
    main()


launch()
